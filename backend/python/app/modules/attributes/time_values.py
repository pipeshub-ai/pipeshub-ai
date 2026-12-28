"""Sent dates, times and lengths of time as whole milliseconds, so that ranges compare numbers.

The one place these texts are read: what is stored and what a filter asks for must convert alike.
"""

import re
from datetime import date, datetime, timedelta, timezone
from typing import Literal

#: The largest whole number every JSON reader keeps exactly.
MAX_MS = 2**53 - 1

_SECOND = 1000
_DAY = 86_400 * _SECOND
# A month and a year have no fixed length: these are the averages (365.2425 days a year), for comparing only.
_UNITS = (31_556_952 * _SECOND, 2_629_746 * _SECOND, 7 * _DAY, _DAY, 3600 * _SECOND, 60 * _SECOND, _SECOND)
# ISO 8601, and weeks may stand beside the other units. At most 16 digits, more cannot be in range.
_N = r"([0-9]{1,16})"
_DURATION = re.compile(
    rf"P(?:{_N}Y)?(?:{_N}M)?(?:{_N}W)?(?:{_N}D)?(?:T(?:{_N}H)?(?:{_N}M)?(?:{_N}(?:\.([0-9]{{1,3}}))?S)?)?"
)
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:[0-5]\d)", re.ASCII)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def to_ms(kind: Literal["DATE", "DATETIME", "DURATION"], value: object) -> int | None:
    """``value`` as sent, in milliseconds (since 1970 UTC for a date or a time); None when it is not one.

    A DATE is ``2026-12-25``. A DATETIME is a time with an offset, or epoch milliseconds. A DURATION is ISO 8601
    (``P2W1D``, ``PT1H30M``) or whole milliseconds.
    """
    if isinstance(value, int) and not isinstance(value, bool) and kind != "DATE":
        low = 0 if kind == "DURATION" else -MAX_MS
        return value if low <= value <= MAX_MS else None
    if not isinstance(value, str):
        return None
    if kind == "DURATION":
        return _duration(value)
    if not (_DATE if kind == "DATE" else _TIME).fullmatch(value):
        return None
    try:
        if kind == "DATE":
            return (date.fromisoformat(value) - _EPOCH.date()).days * _DAY
        return (datetime.fromisoformat(value) - _EPOCH) // timedelta(milliseconds=1)
    except (ValueError, OverflowError):
        return None


def _duration(text: str) -> int | None:
    match = _DURATION.fullmatch(text)
    if match is None or text.endswith(("P", "T")):
        return None
    *counts, fraction = match.groups()
    total = sum(int(count) * unit for count, unit in zip(counts, _UNITS, strict=True) if count)
    total += int((fraction or "").ljust(3, "0"))
    return total if total <= MAX_MS else None
