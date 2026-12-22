"""An invoice as a PDF, laid out like the owner's two samples (1 Dec 2026): one page layout
for the lease invoice and the maintenance invoice.

Every value comes from records: the seller (with the bank details, SAC codes and signature)
is the company profile of the property the invoice is for; without one there is no PDF.
Seller, buyer and property are kept on the invoice when it is issued, so a later edit never
changes it. With GST it is a "TAX INVOICE" with CGST and SGST (invoice_tax.py); without, it
is an "INVOICE" that says it is not one. Internal notes and payments are never printed. The
signature is the seller's uploaded image, printed only once the invoice is issued; no invoice
is issued without it (3 Dec 2026), and a draft shows an empty space for it.
"""

from __future__ import annotations

import io
import unicodedata
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.models.account import Account
from app.models.booking import Booking
from app.models.building import Building, Floor
from app.models.company import CompanyProfile
from app.models.enums import ChargeCategory, ContractType, InvoiceStatus
from app.models.invoice import Invoice
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.schemas.invoice import InvoiceRead
from app.services.amount_words import rupees_in_words
from app.services.contracts import group_members
from app.services.coworking_terms import money
from app.services.customer_rentals import add_months
from app.services.invoice_tax import has_gst, invoice_totals
from app.services.property_address import full_address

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
    "signatory_name",
    "lease_sac_code",
    "maintenance_sac_code",
)
BUYER = ("name", "company_name", "registered_address", "gstin", "email", "phone")
# What every invoice needs from its issuer, with or without GST (22 Dec 2026): who it is,
# where, and the account the customer pays into. GSTIN and SAC codes are checked for a tax
# invoice (invoice_tax.issue_problems), the signature image by the invoice service.
REQUIRED_SELLER = (
    ("legal_name", "legal name"),
    ("registered_address", "registered address"),
    ("bank_name", "bank name"),
    ("bank_account_name", "bank account holder's name"),
    ("bank_account_number", "bank account number"),
    ("bank_ifsc", "bank IFSC"),
)


def seller_problems(seller: dict[str, Any]) -> list[str]:
    """The issuer details an invoice cannot be issued without; worded like the GST checks,
    so a detail both ask for is listed once."""
    return [
        f"Missing: The seller's {label} (company profile)."
        for key, label in REQUIRED_SELLER
        if not (seller.get(key) or "").strip()
    ]


NO_SELLER = (
    "The PDF needs the company that bills this invoice. Link a company profile to the "
    "property (Contracts > Company Profiles). If the invoice has no contract and the tenant "
    "uses more than one company's properties, make it again with its contract."
)
TAX_NOTE = (
    "This is not a GST tax invoice: GST is not calculated or shown separately on this document."
)
# Which of the seller's SAC codes a line prints.
SAC = {
    ChargeCategory.SPACE_FEE: "lease_sac_code",
    ChargeCategory.MAINTENANCE_FEE: "maintenance_sac_code",
}


def invoice_place(session: Session, invoice: Invoice) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The property and space the invoice is for, from its contract or booking."""
    if invoice.contract_id is not None:
        row = session.execute(
            select(TenantOccupancy.property_id, TenantOccupancy.space_id).where(
                TenantOccupancy.id == invoice.contract_id
            )
        ).one_or_none()
    elif invoice.booking_id is not None:
        row = session.execute(
            select(Booking.property_id, Booking.space_id).where(Booking.id == invoice.booking_id)
        ).one_or_none()
    else:
        row = None
    return (row[0], row[1]) if row else (None, None)


def _seller(session: Session, invoice: Invoice, tenant_id: uuid.UUID) -> CompanyProfile | None:
    """The issuer (14 Dec 2026): the one chosen on the invoice, else the space's default
    issuer, else the company of the contract's or booking's property. Without a contract
    or booking, the company of the tenant's properties when they all have the same one;
    never a guess."""
    if invoice.issuer_profile_id is not None:
        return session.get(CompanyProfile, invoice.issuer_profile_id)
    property_id, space_id = invoice_place(session, invoice)
    if space_id is not None:
        default = session.scalar(select(Space.default_issuer_id).where(Space.id == space_id))
        if default is not None:
            return session.get(CompanyProfile, default)
    if property_id is not None:
        properties = select(Property.id).where(Property.id == property_id)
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


def _tenant_of(session: Session, invoice: Invoice) -> uuid.UUID:
    return session.scalars(select(Account.tenant_id).where(Account.id == invoice.account_id)).one()


def resolve_issuer(
    session: Session, invoice: Invoice, tenant_id: uuid.UUID | None = None
) -> CompanyProfile | None:
    """Who issues (or issued) the invoice, as a profile. ``tenant_id`` for an invoice that
    is not saved yet."""
    return _seller(session, invoice, tenant_id or _tenant_of(session, invoice))


def seller_signature(
    session: Session, invoice: Invoice, tenant_id: uuid.UUID | None = None
) -> str | None:
    """Where the seller's signature image is now; kept on the invoice when it is issued."""
    seller = resolve_issuer(session, invoice, tenant_id)
    return seller.signature_path if seller else None


def _place(session: Session, invoice: Invoice) -> dict[str, Any] | None:
    """The property and spaces the invoice is for; None when it names no contract or
    booking."""
    contract = booking = None
    if invoice.contract_id is not None:
        contract = session.get(TenantOccupancy, invoice.contract_id)
        space_ids = {m.space_id for m in group_members(session, contract)} if contract else set()
    elif invoice.booking_id is not None:
        booking = session.get(Booking, invoice.booking_id)
        space_ids = {booking.space_id} if booking else set()
    found = contract or booking
    if found is None:
        return None
    prop = session.get(Property, found.property_id)
    if prop is None:
        return None
    spaces = list(
        session.scalars(select(Space).where(Space.id.in_(space_ids)).order_by(Space.name))
    )
    floors = session.scalars(
        select(Floor.name)
        .where(Floor.id.in_({s.floor_id for s in spaces if s.floor_id}))
        .order_by(Floor.level_number)
    ).all()
    buildings = session.scalars(
        select(Building.name)
        .where(Building.id.in_({s.building_id for s in spaces if s.building_id}))
        .order_by(Building.name)
    ).all()
    names: list[str] = []
    for name in (prop.name, *buildings, *floors, *(s.name for s in spaces)):
        if name.casefold() not in (n.casefold() for n in names):  # a whole floor, once
            names.append(name)
    kind = next((s.contract_type for s in spaces if s.contract_type), None)
    if contract is not None:
        kind = contract.contract_type or kind
    if booking is not None:
        heading = "Booked Space"
    elif kind == ContractType.COWORKING_LICENCE:
        heading = "Licensed Space"
    else:
        heading = "Leased Property"
    address = full_address(prop)
    return {
        "heading": heading,
        "text": ", ".join([*names, address] if address else names),
        "state": prop.state,
    }


def invoice_details(session: Session, invoice: Invoice) -> dict[str, Any] | None:
    """Seller, buyer and booking to print; None when the billing company is not known."""
    if invoice.issued_details:
        return invoice.issued_details
    tenant = session.scalars(
        select(Tenant)
        .join(Account, Account.tenant_id == Tenant.id)
        .where(Account.id == invoice.account_id)
    ).one()
    return details_for(session, invoice, tenant)


def details_for(session: Session, invoice: Invoice, tenant: Tenant) -> dict[str, Any] | None:
    """As ``invoice_details``, for an invoice that may not be saved yet (a preview)."""
    seller = _seller(session, invoice, tenant.id)
    if seller is None:
        return None
    return {
        "seller": {k: getattr(seller, k) for k in SELLER},
        "buyer": {k: getattr(tenant, k) for k in BUYER},
        "place": _place(session, invoice),
    }


def invoice_pdf(
    session: Session,
    invoice: Invoice,
    read: InvoiceRead,
    signature: bytes | None = None,
    logo: bytes | None = None,
) -> bytes:
    details = invoice_details(session, invoice)
    if details is None:
        raise ConflictError(NO_SELLER)
    return render(read, details, signature, logo)


def whole_months(start: date | None, end: date | None) -> int | None:
    """How many whole months a period is (1 to 12), if it is exactly that."""
    if start is None or end is None:
        return None
    return next((n for n in range(1, 13) if add_months(start, n) - timedelta(days=1) == end), None)


# --- drawing ----------------------------------------------------------------------------

# Tinos (SIL Open Font License, see OFL.txt there): it has the rupee sign, which the fonts
# built into PDF do not, and the servers have no other fonts.
FONTS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
REGULAR, BOLD_FONT = "Tinos", "Tinos-Bold"
pdfmetrics.registerFont(TTFont(REGULAR, FONTS / "Tinos-Regular.ttf"))
pdfmetrics.registerFont(TTFont(BOLD_FONT, FONTS / "Tinos-Bold.ttf"))

INK = colors.black
SHADE = colors.HexColor("#d9d9d9")
MUTED = colors.HexColor("#6b7280")
BASE = ParagraphStyle("base", fontName=REGULAR, fontSize=10, leading=12, textColor=INK)
SMALL = ParagraphStyle("small", parent=BASE, fontSize=8, leading=10, textColor=MUTED)
BOLD = ParagraphStyle("bold", parent=BASE, fontName=BOLD_FONT)
CENTER = ParagraphStyle("center", parent=BASE, alignment=TA_CENTER)
CENTER_BOLD = ParagraphStyle("center-bold", parent=BOLD, alignment=TA_CENTER)
RIGHT = ParagraphStyle("right", parent=BASE, alignment=TA_RIGHT)
RIGHT_BOLD = ParagraphStyle("right-bold", parent=BOLD, alignment=TA_RIGHT)
TITLE = ParagraphStyle("title", parent=CENTER_BOLD, fontSize=13, leading=15)

WIDTH = 182 * mm
THIN, THICK = 0.6, 1.3
ITEM_ROWS = 6  # the samples always have six, empty ones included
SIGNATURE_WIDTH, SIGNATURE_HEIGHT = 48 * mm, 14 * mm
LOGO_WIDTH, LOGO_HEIGHT = 50 * mm, 16 * mm


def _text(value: object) -> str:
    """Safe for a paragraph. Only Western European letters and the rupee sign are printed;
    other scripts are refused rather than printed wrongly (a name must never be garbled)."""
    text = str(value).replace("\u00a0", " ").replace("\u2011", "-")
    text = unicodedata.normalize("NFC", text)
    try:
        text.replace("₹", "").encode("cp1252")
    except UnicodeEncodeError as exc:
        bad = exc.object[exc.start : exc.end]
        raise ConflictError(
            f'The PDF cannot print "{bad}". Names, addresses and line descriptions must be '
            "in English letters."
        ) from None
    return escape(text).replace("\n", "<br/>")


def _p(value: object, style: ParagraphStyle = BASE) -> Paragraph:
    return Paragraph(_text(value), style)


def _block(rows: list[tuple[str | None, Any]]) -> list[Paragraph]:
    return [_p(f"{label} {value}" if label else value) for label, value in rows if value]


def _table(rows: list[list[Any]], widths: list[float], style: list[tuple], **more: Any) -> Table:
    """A full-width part of the form. Each part draws the left and right edge of the frame."""
    return Table(
        rows,
        colWidths=[WIDTH * w for w in widths],
        style=[
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 1),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            *style,
            ("LINEBEFORE", (0, 0), (0, -1), THICK, INK),
            ("LINEAFTER", (-1, 0), (-1, -1), THICK, INK),
        ],
        **more,
    )


def _gap(height: float) -> Table:
    return _table([[""]], [1], [], rowHeights=[height])


def _picture(data: bytes, box: tuple[float, float], what: str) -> Image:
    try:
        width, height = ImageReader(io.BytesIO(data)).getSize()
    except Exception as exc:
        raise ConflictError(f"The {what} image on this invoice could not be read.") from exc
    scale = min(box[0] / width, box[1] / height)
    return Image(io.BytesIO(data), width * scale, height * scale, mask="auto")


def _signature(data: bytes) -> Image:
    return _picture(data, (SIGNATURE_WIDTH, SIGNATURE_HEIGHT), "signature")


def _logo(data: bytes) -> Image:
    image = _picture(data, (LOGO_WIDTH, LOGO_HEIGHT), "logo")
    image.hAlign = "LEFT"
    return image


def _words(total: Decimal) -> str:
    """As on the samples: "... Five Hundred and Ninety Six Only"."""
    words = rupees_in_words(total).removeprefix("Rupees ")
    if int(total) % 1000 > 100 and int(total) % 100:
        before, _, after = words.rpartition("Hundred ")
        words = f"{before}Hundred and {after}"
    return words


def _rate(value: Decimal) -> str:
    return f"{value.normalize():f}%"


def render(
    read: InvoiceRead,
    details: dict[str, Any],
    signature: bytes | None = None,
    logo: bytes | None = None,
) -> bytes:
    seller, buyer, place = details["seller"], details["buyer"], details.get("place")
    taxed = has_gst(read.gst_treatment) and read.gst_rate is not None
    totals = invoice_totals([x.amount for x in read.lines], read.gst_treatment, read.gst_rate)
    sign = "₹" if read.currency == "INR" else read.currency

    def amount(value: Decimal) -> str:
        return f"{sign} {money(value)}"

    number = read.invoice_number or read.reference
    if taxed and not read.invoice_number:
        number = "Given when issued" if read.status == InvoiceStatus.DRAFT else read.reference
    title = "TAX INVOICE" if taxed else "INVOICE"
    out = io.BytesIO()
    document = SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=(A4[0] - WIDTH) / 2,
        rightMargin=(A4[0] - WIDTH) / 2,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"{title} {number}",
        author=seller["legal_name"],
    )
    under = ("LINEBELOW", (0, 0), (-1, -1), THIN, INK)

    # The issuer's logo, above the title, when its profile has one.
    story: list[Any] = [_logo(logo), Spacer(1, 3 * mm)] if logo else []
    story += [
        _table([[_p(title, TITLE)]], [1], [("LINEABOVE", (0, 0), (-1, 0), THICK, INK), under]),
        _table(
            [
                [
                    [
                        _p("Bill to:", BOLD),
                        _p(buyer["company_name"] or buyer["name"], BOLD),
                        *_block([(None, buyer["registered_address"])]),
                    ],
                    [
                        _p("Invoice by:"),
                        _p(seller["legal_name"], BOLD),
                        *_block([(None, seller["registered_address"])]),
                    ],
                ],
                [
                    _block([("GST#", buyer["gstin"]), ("Email:", buyer["email"])]) or "",
                    _block([("GST#", seller["gstin"]), ("Email:", seller["email"])]) or "",
                ],
            ],
            [0.45, 0.55],
            [
                under,
                ("LINEAFTER", (0, 0), (0, -1), THIN, INK),
                ("VALIGN", (0, 0), (-1, 0), "BOTTOM"),
                ("VALIGN", (0, 1), (-1, 1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, 0), 22),
                ("TOPPADDING", (0, 1), (-1, 1), 8),
            ],
        ),
        _gap(5 * mm),
    ]

    period = ""
    if read.period_start:
        period = f"{read.period_start:%d-%b-%y}"
        if read.period_end and read.period_end != read.period_start:
            period += f" to {read.period_end:%d-%b-%y}"
    about = [
        ("Invoice#", number),
        ("Invoice Date", f"{read.invoice_date:%d/%b/%y}"),
        ("Invoice Due Date", f"{read.due_date:%d/%b/%y}" if read.due_date else ""),
        ("Invoice Period", period),
    ]
    where: Any = ""
    if place:
        where = [_p(place["heading"], BOLD), Spacer(1, 4), _p(place["text"])]
    rows = [[where if n == 0 else "", "", _p(k), _p(v, RIGHT)] for n, (k, v) in enumerate(about)]
    boxes = [
        ("SPAN", (0, 0), (0, -1)),
        ("VALIGN", (0, 0), (0, -1), "TOP"),
        ("GRID", (2, 0), (3, -1), THIN, INK),
        ("BACKGROUND", (3, 0), (3, -1), SHADE),
    ]
    if place:
        boxes.append(("BOX", (0, 0), (0, -1), THIN, INK))
    story += [_table(rows, [0.45, 0.15, 0.16, 0.24], boxes), _gap(5 * mm)]

    months = whole_months(read.period_start, read.period_end) if read.contract_reference else None
    headings = ("Sr#", "Description", "HSN/SAC", "Rate", "Monthly Rate", "Amount")
    items: list[list[Any]] = [[_p(h, CENTER_BOLD) for h in headings]]
    for line, value in zip(read.lines, totals.lines, strict=True):
        monthly = ""
        if months and line.category in SAC and (value * 100) % months == 0:
            monthly = amount(value / months)
        sac = seller.get(SAC[line.category]) if line.category in SAC else None
        items.append(
            [
                _p(len(items), RIGHT),
                _p(line.description),
                _p(sac or "", RIGHT),
                "",
                _p(monthly, RIGHT),
                _p(amount(value), RIGHT),
            ]
        )
    if taxed and read.gst_rate is not None:
        for name, tax in (("CGST", totals.cgst), ("SGST", totals.sgst)):
            rate = _p(_rate(read.gst_rate / 2), RIGHT)
            items.append([_p(len(items), RIGHT), _p(name), "", rate, "", _p(amount(tax), RIGHT)])
    items += [[_p(" ")] + [""] * 5 for _ in range(ITEM_ROWS + 1 - len(items))]
    story.append(
        _table(
            items,
            [0.05, 0.37, 0.12, 0.09, 0.16, 0.21],
            [("GRID", (0, 0), (-1, -1), THIN, INK)],
            repeatRows=1,
        )
    )

    # A tax invoice's total is in whole rupees, so it is printed without paise.
    total = amount(totals.total).removesuffix(".00") if taxed else amount(totals.total)
    closing: list[Any] = [
        _table(
            [[_p("Total Invoice Amount", CENTER), _p(total, RIGHT_BOLD)]],
            [0.79, 0.21],
            [under, ("LINEAFTER", (0, 0), (0, 0), THIN, INK)],
        )
    ]
    if read.currency == "INR":
        words = escape(_words(totals.total))
        line = Paragraph(f'Amount in Words: <font name="{BOLD_FONT}">{words}</font>', CENTER)
        closing.append(_table([[line]], [1], [under]))

    bank: list[Any] = []
    if read.status != InvoiceStatus.CANCELLED:
        if seller["bank_account_number"] and seller["bank_ifsc"]:
            branch = ", ".join(x for x in (seller["bank_name"], seller["bank_branch"]) if x)
            bank = _block(
                [
                    ("Beneficiary Name:", seller["bank_account_name"]),
                    ("Beneficiary A/C#", seller["bank_account_number"]),
                    ("IFSC Code:", seller["bank_ifsc"]),
                    ("Beneficiary Bank:", branch),
                ]
            )
        bank += _block([("UPI:", seller["upi_id"])])
    signed: list[Any] = [Spacer(1, SIGNATURE_HEIGHT)]
    if signature is not None and read.status == InvoiceStatus.ISSUED:
        signed = [_signature(signature)]
    signed.append(_p(seller.get("signatory_name") or seller["legal_name"], CENTER_BOLD))
    if bank:
        lessor = place is not None and place["heading"] == "Leased Property"
        heading = "Lessor's Bank Details" if lessor else "Bank Details"
        closing += [_gap(4 * mm), _table([[_p(heading, BOLD)]], [1], [under])]
    closing.append(
        _table(
            [[bank or "", signed]],
            [0.54, 0.46],
            [
                ("LINEAFTER", (0, 0), (0, 0), THIN, INK),
                ("LINEBELOW", (0, 0), (-1, 0), THICK, INK),
                ("ALIGN", (1, 0), (1, 0), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ],
        )
    )
    story.append(KeepTogether(closing))
    if not taxed:
        story += [Spacer(1, 3 * mm), _p(TAX_NOTE, SMALL)]

    mark = {
        InvoiceStatus.DRAFT: "DRAFT - NOT ISSUED",
        InvoiceStatus.CANCELLED: "CANCELLED",
    }.get(read.status)

    def page(canvas: Canvas, _: SimpleDocTemplate) -> None:
        canvas.saveState()
        if mark:
            canvas.setFillColor(colors.HexColor("#b91c1c"), alpha=0.14)
            canvas.setFont(BOLD_FONT, 46)
            canvas.translate(A4[0] / 2, A4[1] / 2)
            canvas.rotate(40)
            canvas.drawCentredString(0, 0, mark)
        canvas.restoreState()
        if canvas.getPageNumber() > 1:
            canvas.setFont(REGULAR, 8)
            canvas.drawRightString(
                A4[0] - 14 * mm, 10 * mm, f"{number} - page {canvas.getPageNumber()}"
            )

    document.build(story, onFirstPage=page, onLaterPages=page)
    return out.getvalue()
