"""``codeVectorScope``: which of a code file's points a vector search may return.

A code file stores one point per code unit, a class-header point per class, a residue point and a record-summary point. Only the
last carries a ``blockType`` (``record_summary``); the others carry none, and every point of any other kind of record does. So
requiring a ``blockType`` that is not ``code`` keeps the summary point of a code file and every point of every other record,
and drops the rest of a code file. The condition is ANDed into MUST: it can only remove points, never admit one.

Limit: a point written before ``blockType`` was recorded has none either, and nothing else tells it from a code unit, so such a point
(of any record) is not matched under ``summary`` until its record is indexed again.
"""
from __future__ import annotations

import dataclasses
from typing import Literal

from app.models.blocks import BlockType, GroupSubType
from app.services.vector_db.const.const import BLOCK_TYPE_FIELD
from app.services.vector_db.models import FieldCondition, FilterExpression

CodeVectorScope = Literal["units", "summary"]
CODE_VECTOR_SCOPES: tuple[str, ...] = ("units", "summary")
DEFAULT_CODE_VECTOR_SCOPE = "units"

# The ``blockType`` of every point that is not a code unit. SQL tables and views store their group's subtype there.
NON_CODE_BLOCK_TYPES: tuple[str, ...] = tuple(sorted(
    {b.value for b in BlockType if b is not BlockType.CODE} | {GroupSubType.SQL_TABLE.value, GroupSubType.SQL_VIEW.value}
))


def summary_only_for_code(expr: FilterExpression, scope: str | None) -> FilterExpression:
    """``expr`` itself for ``units`` (or no scope), else a copy that also requires a non-code ``blockType``. Raises on any other scope."""
    if scope is None or scope == DEFAULT_CODE_VECTOR_SCOPE:
        return expr
    if scope != "summary":
        raise ValueError(f"codeVectorScope must be one of {CODE_VECTOR_SCOPES}")
    return dataclasses.replace(expr, must=[*expr.must, FieldCondition(BLOCK_TYPE_FIELD, values=list(NON_CODE_BLOCK_TYPES))])
