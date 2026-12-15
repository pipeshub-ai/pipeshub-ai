"""``codeVectorScope``: which of a code file's points a vector search may return.

A code file stores one point per symbol, a class-header point per class, a residue point and a record-summary point. The first
three carry a ``unitKind`` (``symbol``, ``class``, ``residue``); the summary point and every point of any other kind of record do not.
So excluding the points whose ``unitKind`` is one of those keeps the summary point of a code file and every point of every other
record, whether or not it has a ``blockType`` (text points indexed before block types were recorded have none), and drops the rest of
a code file. The condition is ANDed into MUST_NOT: it can only remove points, never admit one.

A symbol point written before ``unitKind`` was recorded has none, so it would pass. :mod:`app.services.vector_db.symbol_unit_kind`
marks those points (a back-fill keyed by the code records), and a ``summary`` search is refused until it has finished. Re-indexing a
code record alone does not mark them: a block whose content is unchanged keeps its points, so they must be removed first (see
``docs/indexing-service.md``); the back-fill's completion gate applies either way.
"""
from __future__ import annotations

import dataclasses
from typing import Literal

from app.modules.transformers.code_units import RESIDUE_UNIT_KIND, SYMBOL_UNIT_KIND
from app.services.vector_db.const.const import UNIT_KIND_FIELD
from app.services.vector_db.models import FieldCondition, FilterExpression

CodeVectorScope = Literal["units", "summary"]
CODE_VECTOR_SCOPES: tuple[str, ...] = ("units", "summary")
DEFAULT_CODE_VECTOR_SCOPE = "units"

# The ``unitKind`` of every point that is a part of a code file's text and not its summary.
CODE_UNIT_KINDS: tuple[str, ...] = (SYMBOL_UNIT_KIND, "class", RESIDUE_UNIT_KIND)


def summary_only_for_code(expr: FilterExpression, scope: str | None) -> FilterExpression:
    """``expr`` itself for ``units`` (or no scope), else a copy that also excludes a code file's unit points. Raises on any other scope."""
    if scope is None or scope == DEFAULT_CODE_VECTOR_SCOPE:
        return expr
    if scope != "summary":
        raise ValueError(f"codeVectorScope must be one of {CODE_VECTOR_SCOPES}")
    return dataclasses.replace(expr, must_not=[*expr.must_not, FieldCondition(UNIT_KIND_FIELD, values=list(CODE_UNIT_KINDS))])
