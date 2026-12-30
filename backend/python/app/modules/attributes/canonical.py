"""Value canonicalisation: the one place a stored or asked-for value becomes the form two values are compared in.

The index compares keywords exactly and the graph evaluator compares in Python; if each normalised in its own way, the
same filter would count differently on the two paths (a trailing space, a decomposed accent, a cut long value). Both
call these functions, and ``CANONICALISER_VERSION`` names the rules: a change to them changes what an index already
holds, so it is a definition-side projection input and bumps the version.
"""

from __future__ import annotations

import hashlib
import math
import unicodedata
from datetime import datetime, timezone
from enum import Enum

CANONICALISER_VERSION = 1
#: Longest keyword the index stores. Comparison always uses the whole canonical value; only the stored index form of a
#: longer one is shortened (``index_keyword``).
MAX_KEYWORD_CHARS = 256
_DIGEST_HEX = 32
_DIGEST_MARK = "#"
_KEPT_PREFIX = MAX_KEYWORD_CHARS - _DIGEST_HEX - len(_DIGEST_MARK)


class Case(str, Enum):
    """How a keyword's letter case is settled: a value from a fixed set upper, free text lower, an id as given."""

    UPPER = "upper"
    LOWER = "lower"
    PRESERVE = "preserve"


def canonical_keyword(value: object, case: Case = Case.PRESERVE) -> str | None:
    """None when ``value`` carries no keyword (absent, blank, a structure)."""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return None
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    text = unicodedata.normalize("NFC", text).strip()
    if not text:
        return None
    if case is Case.UPPER:
        text = text.upper()
    elif case is Case.LOWER:
        text = text.lower()
    # Case mapping can decompose (U+0130 lowers to i + combining dot), so normalise again after it.
    return unicodedata.normalize("NFC", text)


def index_keyword(canonical: str) -> str:
    """The index's stored form of a canonical keyword: itself up to the bound, else a prefix plus a digest of the whole.

    A bare cut would make two values that share their first characters one term, which the graph path (comparing whole
    values) would not; the digest keeps them apart and keeps both paths deciding alike. A rewritten form is exactly the
    bound long, so it can only collide with a value of that length ending in the mark and 32 hex digits of its digest.
    """
    if len(canonical) <= MAX_KEYWORD_CHARS:
        return canonical
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:_DIGEST_HEX]
    return f"{canonical[:_KEPT_PREFIX]}{_DIGEST_MARK}{digest}"


def canonical_number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def canonical_epoch_ms(value: object) -> int | None:
    """Epoch ms from epoch ms or an ISO date/datetime string (a date alone, or a time without an offset, is UTC)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        # An int past the float range (JSON text can carry one) is no date; math.isfinite raises on it, as float() does
        # in canonical_number.
        try:
            finite = math.isfinite(value)
        except OverflowError:
            return None
        return int(value) if finite else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


_TRUE = frozenset({"true"})
_FALSE = frozenset({"false"})


def canonical_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
    return None


def keyword_set(values: object, case: Case) -> frozenset[str]:
    """The canonical keywords of one value or a list of them; what a membership test compares."""
    items = values if isinstance(values, (list, tuple, set, frozenset)) else [values]
    return frozenset(k for v in items if (k := canonical_keyword(v, case)) is not None)
