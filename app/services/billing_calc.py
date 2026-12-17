"""Billing calculation engine: part-month (proration) and half-month amounts (migration 0041).

One place works out what a billing period charges, and explains it. It never chooses the
business rule: an administrator sets it as a billing policy (BillingPolicy), and a policy
that is not APPROVED is shown as "Policy not approved" on every result. Nothing here
creates, changes or issues an invoice; it only calculates.

Money is Decimal throughout, never float. GST is the contract's own (invoice_tax.py), and
none is assumed when the contract records none.

Methods (BillingMethod):
* CALENDAR_DAYS  monthly amount x days occupied / days in the period
* FIXED_30_DAYS  monthly amount x days occupied / 30 (at most 30 days are counted)
* HALF_MONTH     half the monthly amount when the days occupied are at most the policy's
                 threshold, otherwise the full amount; nothing when no day is occupied
A space occupied for the whole period always pays the full monthly amount.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.core.errors import BadRequestError
from app.models.enums import BillingMethod, MoneyRounding
from app.services.invoice_tax import has_gst, invoice_totals

ZERO = Decimal("0.00")
MAX_PERIOD_DAYS = 31  # every monthly period, including the 15th-to-14th kind
STEP = {MoneyRounding.NEAREST_PAISA: Decimal("0.01"), MoneyRounding.NEAREST_RUPEE: Decimal("1")}


@dataclass(frozen=True)
class Policy:
    """The rule a calculation follows; a copy of a BillingPolicy row (or a test's own)."""

    name: str
    method: BillingMethod
    start_inclusive: bool = True
    end_inclusive: bool = True
    half_month_threshold_days: int | None = None
    rounding: MoneyRounding = MoneyRounding.NEAREST_PAISA
    prorate_maintenance: bool = True
    approved: bool = False

    def describe(self) -> str:
        how = {
            BillingMethod.CALENDAR_DAYS: "calendar days (monthly x days occupied / days in "
            "the period)",
            BillingMethod.FIXED_30_DAYS: "fixed 30-day month (monthly x days occupied / 30)",
            BillingMethod.HALF_MONTH: f"half month (half when occupied at most "
            f"{self.half_month_threshold_days} days, otherwise full)",
        }[self.method]
        ends = (
            f"start date {'counted' if self.start_inclusive else 'not counted'}, "
            f"end date {'counted' if self.end_inclusive else 'not counted'}"
        )
        maint = "maintenance prorated" if self.prorate_maintenance else "maintenance in full"
        rounding = (
            "to the paisa" if self.rounding == MoneyRounding.NEAREST_PAISA else ("to the rupee")
        )
        return f"{self.name}: {how}; {ends}; {maint}; amounts rounded {rounding}."


@dataclass(frozen=True)
class SpaceTerm:
    """One contract (or space) as billed: its own dates and amounts, never merged."""

    label: str  # e.g. "CT-2026-000026 / CB-001"
    monthly_rent: Decimal
    start: date
    end: date | None = None
    monthly_maintenance: Decimal = ZERO


@dataclass
class LineResult:
    label: str
    source: dict[str, str]
    days_occupied: int
    days_in_period: int
    factor: Decimal
    full_rent: Decimal
    rent: Decimal
    full_maintenance: Decimal
    maintenance: Decimal
    explanation: list[str] = field(default_factory=list)


@dataclass
class Calculation:
    period_start: date
    period_end: date
    policy: str
    policy_approved: bool
    lines: list[LineResult]
    adjustments: Decimal
    rent: Decimal
    maintenance: Decimal
    taxable: Decimal
    gst_treatment: str | None
    gst_rate: Decimal | None
    cgst: Decimal
    sgst: Decimal
    round_off: Decimal
    total: Decimal
    warnings: list[str]
    explanation: list[str]


def _round(amount: Decimal, rounding: MoneyRounding) -> Decimal:
    return amount.quantize(STEP[rounding], ROUND_HALF_UP).quantize(Decimal("0.01"))


def occupied_days(term: SpaceTerm, start: date, end: date, policy: Policy) -> int:
    """Days of [start, end] (both counted) the term occupies, by the policy's rule for
    its own first and last day."""
    first = term.start if policy.start_inclusive else term.start + timedelta(days=1)
    last = term.end
    if last is not None and not policy.end_inclusive:
        last = last - timedelta(days=1)
    lo = max(first, start)
    hi = end if last is None else min(last, end)
    return max((hi - lo).days + 1, 0)


def _factor(days: int, period_days: int, policy: Policy) -> tuple[Decimal, str]:
    if days >= period_days:
        return Decimal(1), f"occupied all {period_days} days: full month"
    if days == 0:
        return Decimal(0), "not occupied in this period"
    if policy.method == BillingMethod.CALENDAR_DAYS:
        return Decimal(days) / Decimal(period_days), f"{days} / {period_days} days"
    if policy.method == BillingMethod.FIXED_30_DAYS:
        counted = min(days, 30)
        return Decimal(counted) / Decimal(30), f"{counted} / 30 days"
    threshold = policy.half_month_threshold_days
    if threshold is None:
        raise BadRequestError("A half-month policy needs its threshold in days.")
    if days <= threshold:
        return Decimal("0.5"), f"{days} days, at most {threshold}: half month"
    return Decimal(1), f"{days} days, more than {threshold}: full month"


def calculate(
    terms: Sequence[SpaceTerm],
    period_start: date,
    period_end: date,
    policy: Policy,
    *,
    gst_treatment: str | None = None,
    gst_rate: Decimal | None = None,
    adjustments: Decimal = ZERO,
    adjustment_note: str | None = None,
) -> Calculation:
    """What the period charges for each term, with the working shown."""
    if period_end < period_start:
        raise BadRequestError("The period ends before it starts.")
    if not terms:
        raise BadRequestError("Nothing to calculate: no contract or space.")
    period_days = (period_end - period_start).days + 1
    if period_days > MAX_PERIOD_DAYS:
        # The amounts are monthly: a longer period would still charge one month.
        raise BadRequestError(
            f"A billing period is at most one month ({MAX_PERIOD_DAYS} days); "
            "work out a longer period month by month."
        )
    warnings: list[str] = []
    if not policy.approved:
        warnings.append("Policy not approved: this is a preview, not the agreed rule.")
    lines: list[LineResult] = []
    for term in terms:
        if term.monthly_rent < 0 or term.monthly_maintenance < 0:
            raise BadRequestError(f"{term.label}: amounts cannot be negative.")
        days = occupied_days(term, period_start, period_end, policy)
        factor, why = _factor(days, period_days, policy)
        rent = _round(term.monthly_rent * factor, policy.rounding)
        m_factor = factor if policy.prorate_maintenance else (Decimal(1) if days else Decimal(0))
        maintenance = _round(term.monthly_maintenance * m_factor, policy.rounding)
        explanation = [f"Rent: {term.monthly_rent} x {why} = {rent}"]
        if term.monthly_maintenance:
            explanation.append(
                f"Maintenance: {term.monthly_maintenance} x "
                f"{why if policy.prorate_maintenance else 'not prorated'} = {maintenance}"
            )
        lines.append(
            LineResult(
                label=term.label,
                source={
                    "monthly_rent": str(term.monthly_rent),
                    "monthly_maintenance": str(term.monthly_maintenance),
                    "commencement": term.start.isoformat(),
                    "expiry": term.end.isoformat() if term.end else "",
                },
                days_occupied=days,
                days_in_period=period_days,
                factor=factor,
                full_rent=term.monthly_rent,
                rent=rent,
                full_maintenance=term.monthly_maintenance,
                maintenance=maintenance,
                explanation=explanation,
            )
        )
    rent = sum((line.rent for line in lines), ZERO)
    maintenance = sum((line.maintenance for line in lines), ZERO)
    amounts = [rent, maintenance] + ([adjustments] if adjustments else [])
    if has_gst(gst_treatment) and gst_rate is None:
        warnings.append("The contract records GST but no rate: GST is not worked out.")
    if gst_treatment is None:
        warnings.append("No GST recorded on the contract: none is added (none is assumed).")
    totals = invoice_totals(amounts, gst_treatment, gst_rate)
    explanation = [
        policy.describe(),
        f"Period {period_start} to {period_end} ({period_days} days).",
    ]
    if adjustments:
        explanation.append(f"Manual adjustment {adjustments}: {adjustment_note or 'no note'}")
    if has_gst(gst_treatment) and gst_rate is not None:
        explanation.append(
            f"GST {gst_rate}% ({gst_treatment.lower()}) on {totals.taxable}: CGST {totals.cgst}"
            f" + SGST {totals.sgst}; total rounded to the rupee ({totals.round_off:+})."
        )
    return Calculation(
        period_start=period_start,
        period_end=period_end,
        policy=policy.describe(),
        policy_approved=policy.approved,
        lines=lines,
        adjustments=adjustments,
        rent=rent,
        maintenance=maintenance,
        taxable=totals.taxable,
        gst_treatment=gst_treatment,
        gst_rate=gst_rate,
        cgst=totals.cgst,
        sgst=totals.sgst,
        round_off=totals.round_off,
        total=totals.total,
        warnings=warnings,
        explanation=explanation,
    )
