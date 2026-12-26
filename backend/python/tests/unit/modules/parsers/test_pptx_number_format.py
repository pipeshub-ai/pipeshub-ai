"""A chart value reads as the slide shows it: the value cached in the chart, under the chart's number format."""

from __future__ import annotations

import pytest

from app.modules.parsers.pptx.number_format import format_number


@pytest.mark.parametrize(
    ("raw", "code", "shown"),
    [
        ("0.125", "0.0%", "12.5%"),
        ("0.125", "0.0 %", "12.5 %"),
        ("0.125", "0%", "13%"),  # rounded half up, as the slide shows it
        ("1234.5", "#,##0.0", "1,234.5"),
        ("77.25", "#,##0.0", "77.3"),
        ("1", "0.00", "1.00"),
        ("5", "000", "005"),
        ("0.5", "#.00", ".50"),
        ("3", "#.##", "3"),
        ("41.5", "General", "41.5"),
        ("41.5", None, "41.5"),
        ("2.0", "General", "2"),
        ("0.30000000000000004", "General", "0.3"),
        ("1234567", '#,##0,"K"', "1,235K"),
        ("-5", "#,##0;(#,##0)", "(5)"),
        ("-5", "0.0", "-5.0"),
        ("0", '0.0;-0.0;"zero"', "zero"),
        ("12.5", '"$"#,##0.00', "$12.50"),
        ("12.5", "[$€-407] #,##0.00", "€ 12.50"),
        ("5", "_($* #,##0_)", "$5"),
        ("7", '0 "units"', "7 units"),
        ("12345.678", "0.00E+00", "1.23E+04"),
        ("0.5", "[Red]0.0", "0.5"),
        ("45000", "yyyy-mm-dd", "2023-03-15"),
        # Formats this reader does not render show the value as stored, never a wrong figure.
        ("5", "[>100]0;0", "5"),
        ("0.5", "# ?/?", "0.5"),
        ("12", "0 0", "12"),
        ("abc", "0.0", "abc"),
        ("NaN", "0.0", "NaN"),
        ("", "0.0", ""),
    ],
)
def test_a_value_is_shown_under_its_number_format(raw: str, code: str | None, shown: str) -> None:
    assert format_number(raw, code) == shown


def test_a_1904_workbook_counts_dates_from_1904() -> None:
    assert format_number("43538", "yyyy-mm-dd", date1904=True) == "2023-03-15"


def test_a_huge_value_or_format_never_raises() -> None:
    assert format_number("1e400", "0.00") == "1e400"
    assert format_number("1.5", "0" * 10_000 + ".0") == "1.5"


@pytest.mark.parametrize(
    ("raw", "code", "shown"),
    [
        # The section is picked before General applies: a zero or negative section still shows.
        ("0", 'General;General;"zero"', "zero"),
        ("-5", "General;General", "5"),
        ("-5", "General;-General", "-5"),
        ("-5", "General", "-5"),
        ("5", "[Blue]General", "5"),
        ("5", 'General" pts"', "5 pts"),
        # A quoted or escaped letter is literal text, not a date code.
        ("1", '"d"', "d"),
        ("1", "0\\d", "1d"),
        # Elapsed time is a duration: shown as stored, never as a date.
        ("1.5", "[h]:mm", "1.5"),
        ("1.5", "[mm]:ss", "1.5"),
        # Office's 1900 calendar has a false 29 February: serials before it start a day later.
        ("1", "yyyy-mm-dd", "1900-01-01"),
        ("59", "yyyy-mm-dd", "1900-02-28"),
        ("60", "yyyy-mm-dd", "60"),
        ("61", "yyyy-mm-dd", "1900-03-01"),
        # A time that rounds up to midnight is the next day.
        ("45000.99999999", "yyyy-mm-dd hh:mm:ss", "2023-03-16T00:00:00"),
        ("45000.99999999", "yyyy-mm-dd", "2023-03-15"),
        # Past the double range General cannot show it: shown as stored.
        ("1E+400", "General", "1E+400"),
        ("1E-400", None, "1E-400"),
    ],
)
def test_review_cases_show_what_the_slide_shows_or_the_stored_value(raw: str, code: str | None, shown: str) -> None:
    assert format_number(raw, code) == shown


@pytest.mark.parametrize(
    ("raw", "code", "shown"),
    [
        # An empty first section does not hide the zero or negative section.
        ("0", ';General;"zero"', "zero"),
        ("-5", ';"minus "0', "minus 5"),
        ("5", ';General;"zero"', "5"),
        # A condition picks the section by value: shown as stored, even around General.
        ("5", '[>=100]General" kg";General" lb"', "5"),
        # A condition in any section, not only the one the sign would pick, changes which section applies.
        ("-5", '[>=100]General" kg";General" lb"', "-5"),
        ("-5", '[>=100]0" kg";0" lb"', "-5"),
        ("0", '[=1]"one";0;"zero"', "0"),
        ("-5", "General;-General", "-5"),
        ("5", "[h]General", "5"),
        # Scientific notation past the double range: shown as stored, not INF or zero.
        ("1e400", "0.00E+00", "1e400"),
        ("1e-400", "0.00E+00", "1e-400"),
        ("12300", "0.00E+00", "1.23E+04"),
        # Decimal overflow while scaling or converting to a date: shown as stored.
        ("1e999999", "yyyy-mm-dd hh:mm:ss", "1e999999"),
        ("1e999999", "0%", "1e999999"),
        ("1e999999", "0,", "1e999999"),
    ],
)
def test_unrendered_or_out_of_range_values_show_as_stored(raw: str, code: str, shown: str) -> None:
    assert format_number(raw, code) == shown
