"""GST and numbers of tax invoices (owner request of 1 Dec 2026, migration 0032).

The GST rate is the one recorded on the contract, or entered on the invoice; none is built
in. As on the owner's samples it is split equally into CGST and SGST, each rounded to the
paisa, and the total is rounded to the nearest rupee (half a rupee goes up).

Only that case is worked out: the seller, the customer (when they have a GSTIN) and the
property in the same state. Anything else (IGST, UTGST) is refused until it is confirmed.

A tax invoice gets its number when it is issued: INV 26-27-065, counting up for each seller
GSTIN and financial year (April to March), so drafts never use one. The first number is
always entered by an administrator, because invoices may have been made outside the app.
Once the app has a year's numbers, the year after starts at 001.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError
from app.models.enums import ChargeCategory, TaxTreatment
from app.models.invoice import Invoice, InvoiceSeries
from app.models.tenant import TenantOccupancy

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
NUMBER_LENGTH = 16  # the most a GST invoice number may have

# The GST state codes, the first two digits of a GSTIN. Union territories that charge UTGST
# instead of SGST are left out on purpose: only CGST and SGST are worked out here.
STATE_CODES = {
    "jammu and kashmir": "01",
    "himachal pradesh": "02",
    "punjab": "03",
    "uttarakhand": "05",
    "haryana": "06",
    "delhi": "07",
    "rajasthan": "08",
    "uttar pradesh": "09",
    "bihar": "10",
    "sikkim": "11",
    "arunachal pradesh": "12",
    "nagaland": "13",
    "manipur": "14",
    "mizoram": "15",
    "tripura": "16",
    "meghalaya": "17",
    "assam": "18",
    "west bengal": "19",
    "jharkhand": "20",
    "odisha": "21",
    "chhattisgarh": "22",
    "madhya pradesh": "23",
    "gujarat": "24",
    "maharashtra": "27",
    "karnataka": "29",
    "goa": "30",
    "kerala": "32",
    "tamil nadu": "33",
    "puducherry": "34",
    "telangana": "36",
    "andhra pradesh": "37",
}


def state_code(name: str | None) -> str | None:
    return STATE_CODES.get(" ".join((name or "").replace("&", "and").casefold().split()))


# --- amounts --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Totals:
    lines: tuple[Decimal, ...]  # each line before GST
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    round_off: Decimal  # already in the total
    total: Decimal


def has_gst(treatment: str | None) -> bool:
    return treatment in (TaxTreatment.INCLUDED, TaxTreatment.ADDITIONAL)


def invoice_totals(
    amounts: Sequence[Decimal], treatment: str | None, rate: Decimal | None
) -> Totals:
    """Without GST: the sum of the lines, as entered and never rounded."""
    entered = sum(amounts, ZERO)
    if not has_gst(treatment) or rate is None:
        return Totals(tuple(amounts), entered, ZERO, ZERO, ZERO, entered)
    lines = tuple(amounts)
    if treatment == TaxTreatment.INCLUDED:
        lines = tuple((a * 100 / (100 + rate)).quantize(CENT, ROUND_HALF_UP) for a in amounts)
    taxable = sum(lines, ZERO)
    half = (taxable * rate / 200).quantize(CENT, ROUND_HALF_UP)
    exact = taxable + half * 2
    # An included price is the total the customer agreed to, whatever its parts round to.
    agreed = entered if treatment == TaxTreatment.INCLUDED else exact
    total = agreed.quantize(Decimal(1), ROUND_HALF_UP).quantize(CENT)
    return Totals(lines, taxable, half, half, total - exact, total)


def check_invoice_gst(treatment: str | None, rate: Decimal | None) -> None:
    if has_gst(treatment):
        if rate is None or not 0 < rate <= 100:
            raise BadRequestError("Enter the GST rate, more than 0 and at most 100.")
    elif rate is not None:
        raise BadRequestError("A GST rate is entered only when GST is included or added.")


def contract_gst(contract: TenantOccupancy | None) -> tuple[str | None, Decimal | None]:
    """The GST recorded on the contract. A rate of 0 says nothing clear about GST, so it
    counts as not recorded."""
    if contract is None or (has_gst(contract.gst_treatment) and not contract.gst_rate):
        return None, None
    return contract.gst_treatment, contract.gst_rate


def issue_problems(
    session: Session,
    invoice: Invoice,
    categories: set[str],
    contract: TenantOccupancy | None,
    details: dict[str, Any] | None,
) -> list[str]:
    """What has to be put right before this invoice is issued. Nothing is filled in."""
    fees = categories - {ChargeCategory.REIMBURSEMENT_FEE.value}
    agreed = contract_gst(contract)
    out: list[str] = []
    if fees and agreed[0] and agreed != (invoice.gst_treatment, invoice.gst_rate):
        out.append("The GST here is not the GST recorded on the contract. Make them the same.")
    if not has_gst(invoice.gst_treatment):
        return out
    if fees != categories:
        out.append(
            "A reimbursed expense already includes its own tax. Bill it on a separate invoice "
            "without GST."
        )
    if invoice.currency != "INR":
        out.append("GST is worked out only for invoices in INR.")
    if details is None:
        out.append("Link a company profile to the property: it is the seller.")
        return out
    seller, buyer, place = details["seller"], details["buyer"], details.get("place")
    for value, missing in (
        (seller["gstin"], "The seller's GSTIN (company profile)."),
        (seller["registered_address"], "The seller's registered address (company profile)."),
        (buyer["registered_address"], "The customer's registered address (tenant)."),
    ):
        if not value:
            out.append(f"Missing: {missing}")
    for category, key, name in (
        (ChargeCategory.SPACE_FEE, "lease_sac_code", "lease"),
        (ChargeCategory.MAINTENANCE_FEE, "maintenance_sac_code", "maintenance"),
    ):
        if category.value in categories and not seller.get(key):
            out.append(f"Missing: the SAC code for {name} (company profile).")
    if place is None:
        out.append("Choose the contract: it says which property and state this is for.")
    elif seller["gstin"]:
        states = {state_code(place["state"]), seller["gstin"][:2]}
        if buyer["gstin"]:
            states.add(buyer["gstin"][:2])
        if len(states) > 1:
            out.append(
                "CGST and SGST are worked out only when the seller, the customer and the "
                f"property ({place['state']}) are in the same state. Ask your accountant how "
                "to bill this one."
            )
    if seller["gstin"]:
        year = financial_year(invoice.invoice_date)
        if next_number(session, seller["gstin"], year) is None:
            out.append(no_series(year))
    return out


# --- numbers --------------------------------------------------------------------------------


def financial_year(day: date) -> str:
    """April to March: 26-27 for 1 Dec 2026."""
    first = day.year if day.month >= 4 else day.year - 1
    return f"{first % 100:02d}-{(first + 1) % 100:02d}"


def number_text(year: str, number: int) -> str:
    return f"INV {year}-{number:03d}"


def _row(session: Session, gstin: str, year: str, *, lock: bool = False) -> InvoiceSeries | None:
    query = select(InvoiceSeries).where(
        InvoiceSeries.gstin == gstin, InvoiceSeries.financial_year == year
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return session.scalar(query)


def _follows(session: Session, gstin: str, year: str) -> bool:
    """The app already has the numbers of the year before."""
    start = int(year[:2])
    before = f"{(start - 1) % 100:02d}-{start:02d}"
    return _row(session, gstin, before) is not None


def next_number(session: Session, gstin: str | None, year: str) -> int | None:
    """The next number, without using it; None until an administrator has entered it."""
    if not gstin:
        return None
    row = _row(session, gstin, year)
    if row is not None:
        return row.last_number + 1
    return 1 if _follows(session, gstin, year) else None


def _start(session: Session, gstin: str, year: str) -> None:
    session.execute(
        insert(InvoiceSeries)
        .values(gstin=gstin, financial_year=year, last_number=0)
        .on_conflict_do_nothing()
    )


def take_number(session: Session, gstin: str, year: str) -> str:
    """The next number, used up when the caller commits. Two invoices issued at the same
    time take turns; one that is not issued after all leaves no gap."""
    if next_number(session, gstin, year) is None:
        raise ConflictError(no_series(year))
    _start(session, gstin, year)
    row = _row(session, gstin, year, lock=True)
    assert row is not None
    text = number_text(year, row.last_number + 1)
    if len(text) > NUMBER_LENGTH:
        raise ConflictError(f"{text} is longer than a GST invoice number may be.")
    row.last_number += 1
    session.flush()  # saved now: the row is always read again, never from memory
    return text


def set_next_number(session: Session, gstin: str, year: str, number: int) -> None:
    """Only forward: a number that was used is never given again."""
    _start(session, gstin, year)
    row = _row(session, gstin, year, lock=True)
    assert row is not None
    if number <= row.last_number:
        raise ConflictError(
            f"{number_text(year, row.last_number)} is already used, so the next number must "
            f"be {row.last_number + 1} or more."
        )
    row.last_number = number - 1
    session.flush()


def no_series(year: str) -> str:
    return (
        f"Enter the next invoice number for {year} on the seller's company profile. The app "
        "does not know which numbers were already used."
    )
