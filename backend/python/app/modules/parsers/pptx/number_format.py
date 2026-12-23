"""A number as an Office chart shows it: the cached value under the chart's number format code.

Covers what charts carry: General, fixed and optional decimals, thousands separators and scaling, percent, literal
text and currency, sections for negatives and zero, scientific notation and dates. A format it does not render
(conditions, fractions, elapsed times, digits split by literals) shows the value as stored, never a wrong figure.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_MAX_FORMAT_CHARS = 255
_MAX_DIGITS = 30  # a format asking for more decimals or digits than this is not a chart's
# Quoted text, an escaped character, a width space or fill (_x, *x), a bracketed tag, an exponent, any character.
_TOKEN = re.compile(r'"([^"]*)"|\\(.)|_.|\*.|\[([^\]]*)\]|(E[+-]|e[+-])|(.)', re.DOTALL)
_PLACEHOLDERS = frozenset("0#?")
_GENERAL = re.compile("general", re.IGNORECASE)
_DATE_TOKENS = frozenset("ymdhs")
# A chart date is a day count with no zone: shown as a plain ISO date (and time).
_EPOCH_1900 = dt.date(1899, 12, 30)
# Office counts 1900 as a leap year: serials before its false 29 February (serial 60) start a day later.
_EPOCH_1900_EARLY = dt.date(1899, 12, 31)
_FALSE_LEAP_DAY = 60
_EPOCH_1904 = dt.date(1904, 1, 1)


def format_number(raw: str, code: str | None, *, date1904: bool = False) -> str:
    """*raw* (a cached ``c:v`` text) under *code*; *raw* itself when it is not a number or *code* is not rendered."""
    try:
        value = Decimal(raw.strip())
    except (InvalidOperation, AttributeError):
        return raw
    if not value.is_finite():
        return raw
    try:
        return _format(value, (code or "")[:_MAX_FORMAT_CHARS], date1904=date1904) or _general(value)
    except (ValueError, ArithmeticError):  # ArithmeticError: decimal's Overflow and InvalidOperation, OverflowError
        return raw


def _general(value: Decimal) -> str:
    # Office shows at most 15 significant digits; a cached 0.30000000000000004 reads 0.3.
    shown = Decimal(format(_double(value), ".15g")).normalize()
    return format(shown, "f")


def _double(value: Decimal) -> float:
    as_float = float(value)
    if not math.isfinite(as_float) or (as_float == 0 and value != 0):
        raise ValueError("value outside the double range")  # Office cannot show it either: shown as stored
    return as_float


def _sections(code: str) -> list[str]:
    sections, current, quoted, escaped = [], [], False, False
    for char in code:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            sections.append("".join(current))
            current = []
            continue
        current.append(char)
    sections.append("".join(current))
    return sections


def _format(value: Decimal, code: str, *, date1904: bool) -> str | None:
    """The shown text, or None to show the value as General."""
    sections = _sections(code)
    # A condition changes which section a value takes, so one in any section makes sign-based selection wrong.
    if any(_condition(section) for section in sections):
        return None
    sign = ""
    if value < 0 and len(sections) > 1:
        section, value = sections[1], -value
    elif value == 0 and len(sections) > 2:
        section = sections[2]
    else:
        section = sections[0]
        if value < 0:
            sign, value = "-", -value
    if not section.strip() or _unrendered_tag(section):
        return None
    general = _GENERAL.search(section)
    if general and section[:general.start()].count('"') % 2 == 0:
        # General is a token: the section's text around it stays ("General;-General", "[Red]General").
        before, after = section[:general.start()], section[general.end():]
        return sign + _plain_text(before) + _general(value) + _plain_text(after)

    pieces: list[tuple[bool, str]] = []  # (is a pattern character, text)
    unquoted: list[str] = []  # characters outside quotes and escapes: only these can be date or fraction codes
    for quoted, escaped, tag, exponent, char in _TOKEN.findall(section):
        if tag:
            if tag.startswith("$"):
                pieces.append((False, tag[1:].split("-")[0]))
            continue  # a colour or a locale
        if exponent:
            pieces.append((True, exponent.upper()))
        elif char and (char in _PLACEHOLDERS or char in ".,%"):
            pieces.append((True, char))
        elif char:
            pieces.append((False, char))
            unquoted.append(char.lower())
        else:
            pieces.append((False, quoted or escaped))
    plain = "".join(text for is_pattern, text in pieces if is_pattern) + "".join(unquoted)
    if "/" in plain or "@" in plain:
        return None
    if _DATE_TOKENS & set(plain.lower()) and not any(t in _PLACEHOLDERS for p, t in pieces if p):
        return _date(value, plain, date1904=date1904)

    marks = [i for i, (is_pattern, text) in enumerate(pieces) if is_pattern and text in _PLACEHOLDERS]
    if not marks:
        return _literal(pieces).strip() or None  # a section of text only, such as "zero" for 0
    first, last = marks[0], marks[-1]
    pattern = "".join(text for _, text in pieces[first:last + 1])
    if any(not is_pattern for is_pattern, _ in pieces[first:last + 1]) or not set(pattern) <= set("0#?.,E+-"):
        return None
    # Commas right after the last digit scale by a thousand each; a percent sign anywhere multiplies by a hundred.
    tail = 0
    while last + 1 + tail < len(pieces) and pieces[last + 1 + tail] == (True, ","):
        tail += 1
    percents = sum(1 for is_pattern, text in pieces if is_pattern and text == "%")
    prefix = _literal(pieces[:first])
    suffix = _literal(pieces[last + 1 + tail:])
    value = value * Decimal(100) ** percents / Decimal(1000) ** tail
    return (sign + prefix + _digits(value, pattern) + suffix).strip() or None


def _condition(section: str) -> bool:
    return any(tag[:1] in ("<", ">", "=") for _, _, tag, _, _ in _TOKEN.findall(section) if tag)


def _unrendered_tag(section: str) -> bool:
    for _, _, tag, _, _ in _TOKEN.findall(section):
        if tag and not tag.lower().strip("hms"):
            return True  # elapsed time ([h], [mm], [ss]) is a duration, never a date: not rendered
    return False


def _plain_text(part: str) -> str:
    """The literal text of a part of a section: its characters, quoted and escaped text and currency symbols."""
    texts = []
    for quoted, escaped, tag, exponent, char in _TOKEN.findall(part):
        texts.append(tag[1:].split("-")[0] if tag.startswith("$") else "" if tag else quoted or escaped or exponent or char)
    return "".join(texts)


def _literal(pieces: list[tuple[bool, str]]) -> str:
    return "".join(text if not is_pattern or text == "%" else "" for is_pattern, text in pieces)


def _digits(value: Decimal, pattern: str) -> str:
    if "E" in pattern:  # the exponent token is stored upper case
        mantissa = pattern.split("E")[0]
        decimals = sum(c in _PLACEHOLDERS for c in mantissa.partition(".")[2])
        return f"{_double(value):.{min(decimals, _MAX_DIGITS)}E}"  # float: a two-digit exponent, as Office shows
    whole, _, fraction = pattern.partition(".")
    most = sum(c in _PLACEHOLDERS for c in fraction)
    least = fraction.count("0")
    if most > _MAX_DIGITS or whole.count("0") > _MAX_DIGITS:
        raise ValueError("format asks for too many digits")
    shown = value.quantize(Decimal(1).scaleb(-most), rounding=ROUND_HALF_UP)
    text = f"{shown:,.{most}f}" if "," in whole else f"{shown:.{most}f}"
    integer, _, decimals = text.partition(".")
    while len(decimals) > least and decimals.endswith("0"):
        decimals = decimals[:-1]
    if integer == "0" and "0" not in whole:
        integer = ""
    integer = integer.zfill(whole.count("0")) if "," not in whole else integer
    return f"{integer}.{decimals}" if decimals else integer


def _date(value: Decimal, plain: str, *, date1904: bool) -> str:
    timed = "h" in plain or "s" in plain
    if timed:
        # Rounded as a whole, so a time that rounds up to midnight moves to the next day.
        days, seconds = divmod(int((value * 86400).quantize(Decimal(1), rounding=ROUND_HALF_UP)), 86400)
    else:
        days, seconds = int(value), 0
    day = _day(days, date1904=date1904)
    if not timed:
        return day.isoformat()
    return f"{day.isoformat()}T{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _day(days: int, *, date1904: bool) -> dt.date:
    if date1904:
        return _EPOCH_1904 + dt.timedelta(days=days)
    if days == _FALSE_LEAP_DAY:
        raise ValueError("1900-02-29 does not exist")  # shown as stored
    if 0 < days < _FALSE_LEAP_DAY:
        return _EPOCH_1900_EARLY + dt.timedelta(days=days)
    return _EPOCH_1900 + dt.timedelta(days=days)
