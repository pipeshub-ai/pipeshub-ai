"""The stand-in's own reading of a source's typed fields: which values fit.

Written from the public description alone, so that it does not repeat a mistake of the product.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any

Json = dict[str, Any]
YEAR = 31_556_952_000
PART = {"Y": YEAR, "M": YEAR // 12, "W": 604_800_000, "D": 86_400_000, "h": 3_600_000, "m": 60_000, "s": 1000}


def ms(kind: str, value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    if isinstance(value, int):
        return value if kind == "DATETIME" or (kind == "DURATION" and value >= 0) else None
    if kind == "DURATION":
        if not re.fullmatch(r"P(?=.)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(?=.)(\d+H)?(\d+M)?(\d+(\.\d{1,3})?S)?)?", value):
            return None
        days, _, clock = value[1:].partition("T")
        total = sum(float(n) * PART[u] for n, u in re.findall(r"([\d.]+)([A-Zhms])", days + clock.lower()))
        return round(total) if math.isfinite(total) else None
    try:
        if kind == "DATE":
            found = dt.datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=dt.UTC)
        else:
            found = dt.datetime.fromisoformat(value)
        return None if found.tzinfo is None else round(found.timestamp() * 1000)
    except ValueError:
        return None


def fits(field: Json, value: object) -> bool:
    kind, listed = field["type"], [o["value"] for o in field.get("enumValues", ())]
    if value is None:
        return True
    if kind.endswith("_LIST"):
        one = {**field, "type": kind.removesuffix("_LIST")}
        return isinstance(value, list) and len(value) <= 64 and all(fits(one, v) for v in value) and (kind != "ENUM_LIST" or len(set(value)) == len(value))
    if kind in ("DATE", "DATETIME", "DURATION"):
        return ms(kind, value) is not None
    if kind == "BOOL":
        return isinstance(value, bool)
    if kind in ("INT", "FLOAT"):
        whole = isinstance(value, int) and abs(value) < 2**53
        return not isinstance(value, bool) and (whole or (kind == "FLOAT" and isinstance(value, float) and math.isfinite(value)))
    if not isinstance(value, str) or not value.strip() or len(value.strip().encode()) > 1024:
        return False
    return kind != "ENUM" or value in listed
