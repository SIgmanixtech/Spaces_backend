"""Billing calculation engine (app/services/billing_calc.py).

Every test names the policy it ASSUMES. These policies are test fixtures only: none of them
is the business's agreed rule, which an administrator approves separately.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.errors import BadRequestError
from app.models.enums import BillingMethod, MoneyRounding, TaxTreatment
from app.services.billing_calc import Policy, SpaceTerm, calculate, occupied_days

D = Decimal
# Assumed policies (test fixtures, not the business rule).
CALENDAR = Policy("Test: calendar days", BillingMethod.CALENDAR_DAYS)
FIXED_30 = Policy("Test: fixed 30 days", BillingMethod.FIXED_30_DAYS)
HALF = Policy("Test: half month, 15 days", BillingMethod.HALF_MONTH, half_month_threshold_days=15)
DEC = (date(2026, 12, 1), date(2026, 12, 31))


def test_full_month_rent() -> None:
    """Assumed policy: calendar days. A whole month is the full monthly amount."""
    result = calculate([SpaceTerm("CB-001", D("15000"), date(2026, 11, 1))], *DEC, CALENDAR)
    assert result.lines[0].rent == D("15000.00")
    assert result.lines[0].factor == 1
    assert result.total == D("15000.00")
    assert "Policy not approved" in result.warnings[0]


def test_half_month_rent() -> None:
    """Assumed policy: half month when occupied at most 15 days."""
    term = SpaceTerm("PT-002", D("87450"), date(2026, 12, 17), monthly_maintenance=D("8250"))
    result = calculate([term], *DEC, HALF)
    line = result.lines[0]
    assert line.days_occupied == 15
    assert (line.rent, line.maintenance) == (D("43725.00"), D("4125.00"))
    # One day more is a full month under this assumed rule.
    term16 = SpaceTerm("PT-002", D("87450"), date(2026, 12, 16))
    assert calculate([term16], *DEC, HALF).lines[0].rent == D("87450.00")


def test_mid_month_commencement() -> None:
    """Assumed policy: calendar days, start date counted. 16 of 31 days."""
    result = calculate([SpaceTerm("CB-002", D("12000"), date(2026, 12, 16))], *DEC, CALENDAR)
    assert result.lines[0].days_occupied == 16
    assert result.lines[0].rent == D("6193.55")  # 12000 x 16 / 31 = 6193.548...
    assert any("16 / 31 days" in e for e in result.lines[0].explanation)


def test_mid_month_expiry() -> None:
    """Assumed policy: fixed 30 days, end date counted. Ends 10 Dec: 10 / 30."""
    term = SpaceTerm("X", D("30000"), date(2026, 1, 1), end=date(2026, 12, 10))
    assert calculate([term], *DEC, FIXED_30).lines[0].rent == D("10000.00")
    # The end date not counted (assumed): 9 days.
    exclusive = Policy("Test: end excluded", BillingMethod.FIXED_30_DAYS, end_inclusive=False)
    assert calculate([term], *DEC, exclusive).lines[0].days_occupied == 9


def test_february_in_a_leap_year() -> None:
    """Assumed policy: calendar days. Feb 2028 has 29 days; from 15 Feb is 15 / 29."""
    term = SpaceTerm("X", D("29000"), date(2028, 2, 15))
    result = calculate([term], date(2028, 2, 1), date(2028, 2, 29), CALENDAR)
    assert result.lines[0].days_in_period == 29
    assert result.lines[0].rent == D("15000.00")


def test_february_in_a_non_leap_year() -> None:
    """Assumed policies: calendar days (14 / 28) and fixed 30 days (14 / 30)."""
    term = SpaceTerm("X", D("28000"), date(2027, 2, 15))
    feb = (date(2027, 2, 1), date(2027, 2, 28))
    assert calculate([term], *feb, CALENDAR).lines[0].rent == D("14000.00")
    assert calculate([term], *feb, FIXED_30).lines[0].rent == D("13066.67")
    # The whole of February is always a full month, even under a 30-day rule.
    whole = SpaceTerm("X", D("28000"), date(2027, 1, 1))
    assert calculate([whole], *feb, FIXED_30).lines[0].rent == D("28000.00")


def test_different_commencement_dates_for_several_spaces() -> None:
    """Assumed policy: calendar days. Akash-like example (isolated test values): CB-001
    from 1 Nov and CB-002 from 1 Dec stay two lines with their own dates."""
    terms = [
        SpaceTerm("CT-2026-000026 / CB-001", D("15000"), date(2026, 11, 1)),
        SpaceTerm("CT-2026-000027 / CB-002", D("12000"), date(2026, 12, 1)),
    ]
    nov = calculate(terms, date(2026, 11, 1), date(2026, 11, 30), CALENDAR)
    assert [line.rent for line in nov.lines] == [D("15000.00"), D("0.00")]
    dec = calculate(terms, *DEC, CALENDAR)
    assert [line.rent for line in dec.lines] == [D("15000.00"), D("12000.00")]
    assert dec.rent == D("27000.00")
    assert [line.source["commencement"] for line in dec.lines] == ["2026-11-01", "2026-12-01"]


def test_different_rent_per_space_mid_month() -> None:
    """Assumed policy: calendar days. Each space keeps its own rent and days."""
    terms = [
        SpaceTerm("A", D("31000"), date(2026, 12, 1)),
        SpaceTerm("B", D("62000"), date(2026, 12, 22)),  # 10 days
    ]
    result = calculate(terms, *DEC, CALENDAR)
    assert [line.rent for line in result.lines] == [D("31000.00"), D("20000.00")]


def test_maintenance_proration() -> None:
    """Assumed policies: calendar days with maintenance prorated, and without."""
    term = SpaceTerm("X", D("31000"), date(2026, 12, 21), monthly_maintenance=D("3100"))
    assert calculate([term], *DEC, CALENDAR).lines[0].maintenance == D("1100.00")
    full = Policy(
        "Test: maintenance in full", BillingMethod.CALENDAR_DAYS, prorate_maintenance=False
    )
    assert calculate([term], *DEC, full).lines[0].maintenance == D("3100.00")


def test_gst_rounding() -> None:
    """Assumed policy: calendar days, rounded to the paisa. GST is the contract's rate
    (18% here only as test input), split CGST/SGST, total to the nearest rupee."""
    term = SpaceTerm("X", D("12000"), date(2026, 12, 16))  # 6193.55
    result = calculate(
        [term], *DEC, CALENDAR, gst_treatment=TaxTreatment.ADDITIONAL, gst_rate=D("18")
    )
    assert result.taxable == D("6193.55")
    assert result.cgst == result.sgst == D("557.42")  # 6193.55 x 9% = 557.4195
    assert result.total == D("7308.00")  # 7308.39 rounded to the rupee
    assert result.round_off == D("-0.39")
    rupee = Policy("Test: rupee", BillingMethod.CALENDAR_DAYS, rounding=MoneyRounding.NEAREST_RUPEE)
    assert calculate([term], *DEC, rupee).lines[0].rent == D("6194.00")
    # No GST recorded: none is added, and the result says so.
    plain = calculate([term], *DEC, CALENDAR)
    assert plain.cgst == 0 and any("none is assumed" in w for w in plain.warnings)


def test_contract_renewal() -> None:
    """Assumed policy: calendar days. The old contract ends 15 Dec, its renewal starts
    16 Dec at a new rent: the month is split between them, never charged twice."""
    terms = [
        SpaceTerm("CT-old", D("31000"), date(2025, 12, 16), end=date(2026, 12, 15)),
        SpaceTerm("CT-renewal", D("62000"), date(2026, 12, 16)),
    ]
    result = calculate(terms, *DEC, CALENDAR)
    assert [line.days_occupied for line in result.lines] == [15, 16]
    assert [line.rent for line in result.lines] == [D("15000.00"), D("32000.00")]
    assert sum(line.days_occupied for line in result.lines) == 31


def test_period_and_input_checks() -> None:
    """Duplicate contract-months are prevented by the drafts' unique key (see
    test_automatic_invoices::test_one_monthly_draft_per_contract_and_never_twice); the
    engine itself refuses impossible input."""
    with pytest.raises(BadRequestError):
        calculate([SpaceTerm("X", D("1"), date(2026, 1, 1))], date(2026, 12, 2), *DEC[:1], CALENDAR)
    with pytest.raises(BadRequestError):
        calculate([], *DEC, CALENDAR)
    with pytest.raises(BadRequestError):
        calculate([SpaceTerm("X", D("-1"), date(2026, 1, 1))], *DEC, CALENDAR)
    no_threshold = Policy("Test: bad", BillingMethod.HALF_MONTH)
    with pytest.raises(BadRequestError):
        calculate([SpaceTerm("X", D("1"), date(2026, 12, 20))], *DEC, no_threshold)
    # Start date not counted (assumed): starting on the last day occupies nothing.
    late = Policy("Test: start excluded", BillingMethod.CALENDAR_DAYS, start_inclusive=False)
    assert occupied_days(SpaceTerm("X", D("1"), date(2026, 12, 31)), *DEC, late) == 0


def test_thirty_and_thirty_one_day_months() -> None:
    """Assumed policies: calendar days and fixed 30 days, both ends counted. The same
    start day charges differently in a 30-day and a 31-day month only by calendar days."""
    rent = Decimal("31000.00")
    november = calculate(
        [SpaceTerm("T / 30", rent, date(2027, 11, 16))],
        date(2027, 11, 1),
        date(2027, 11, 30),
        CALENDAR,
    )
    assert november.lines[0].days_occupied == 15 and november.rent == Decimal("15500.00")
    december = calculate(
        [SpaceTerm("T / 31", rent, date(2027, 12, 16))],
        date(2027, 12, 1),
        date(2027, 12, 31),
        CALENDAR,
    )
    assert december.lines[0].days_occupied == 16 and december.rent == Decimal("16000.00")
    # Fixed 30: 16 days are 16/30 in either month.
    for start, end in (
        (date(2027, 11, 1), date(2027, 11, 30)),
        (date(2027, 12, 1), date(2027, 12, 31)),
    ):
        fixed = calculate([SpaceTerm("T", rent, end - timedelta(days=15))], start, end, FIXED_30)
        assert fixed.rent == Decimal("16533.33")
    # A whole 31-day or 28/29-day month is the full amount, never 31/30 or 28/30.
    for start, end in (
        (date(2027, 12, 1), date(2027, 12, 31)),
        (date(2028, 2, 1), date(2028, 2, 29)),
    ):
        assert calculate([SpaceTerm("T", rent, start)], start, end, FIXED_30).rent == rent


def test_half_month_in_february() -> None:
    """Assumed policy: half month when occupied at most 15 days. From 15 Feb 2028 (leap
    year) is 15 days: half. From 14 Feb 2028 is 16 days: full."""
    rent = Decimal("10000.00")
    feb = (date(2028, 2, 1), date(2028, 2, 29))
    assert calculate([SpaceTerm("T", rent, date(2028, 2, 15))], *feb, HALF).rent == Decimal(
        "5000.00"
    )
    assert calculate([SpaceTerm("T", rent, date(2028, 2, 14))], *feb, HALF).rent == rent


def test_a_period_is_at_most_one_month() -> None:
    """Assumed policy: calendar days. The amounts are monthly, so a quarter is refused
    instead of charging one month; a 15th-to-14th month is accepted."""
    term = [SpaceTerm("T", Decimal("12000.00"), date(2027, 1, 1))]
    with pytest.raises(BadRequestError, match="at most one month"):
        calculate(term, date(2027, 1, 1), date(2027, 3, 31), CALENDAR)
    across = calculate(term, date(2027, 12, 15), date(2028, 1, 14), CALENDAR)
    assert across.lines[0].days_in_period == 31 and across.rent == Decimal("12000.00")
