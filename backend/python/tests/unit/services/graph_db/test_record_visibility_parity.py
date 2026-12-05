"""Every form of the "live record" predicate selects the same stored values.

A record is live unless ``isDeleted`` is the boolean true: a missing property, a null, false, and any stored value that is not a boolean (a string, a
number) are live, as in Python (``is_live_record``) and SQL (``sql_live_record``, a json compare against true). The Cypher and AQL texts are
evaluated here over each stored value with the languages' own equality (a value of another type is never equal to a boolean; a comparison with null
is null, and WHERE keeps only true), so a form that differs for any of them fails, whatever the shape of its text (an OR, a coalesce, an IN list).
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    aql_placeholder_filter,
    aql_record_visibility,
    cypher_placeholder_filter,
    cypher_record_visibility,
    cypher_record_visibility_flat,
    is_live_record,
    matches_visibility,
)

MISSING = object()
# A stored value of isDeleted (MISSING: the record has no such property).
STORED = [MISSING, None, True, False, "true", "false", "x", "", 0, 1, [True], {"a": 1}]


def _eq(a: Any, b: Any) -> bool | None:  # noqa: ANN401
    """Cypher and AQL equality of two values: null with anything (null too) is null in Cypher; a boolean is equal only to the same boolean."""
    if a is None or b is None:
        return None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b


def _not(a: bool | None) -> bool | None:
    return None if a is None else not a


def _or(a: bool | None, b: bool | None) -> bool | None:
    if a is True or b is True:
        return True
    return None if a is None or b is None else False


def _and(a: bool | None, b: bool | None) -> bool | None:
    if a is False or b is False:
        return False
    return None if a is None or b is None else True


def _in(a: Any, items: list[Any]) -> bool | None:  # noqa: ANN401
    results = [_eq(a, i) for i in items]
    if any(r is True for r in results):
        return True
    return None if a is None or any(r is None for r in results) else False


class _Parser:
    """The Cypher / AQL subset the predicates use: ``OR``/``AND``/``NOT``, ``=``/``==``/``<>``/``!=``, ``IN [..]``, ``IS NULL``, ``coalesce(a, b)``,
    ``<var>.isDeleted``, ``true``/``false``/``null``, parentheses."""

    def __init__(self, text: str, value: Any, *, aql: bool) -> None:  # noqa: ANN401
        self.tokens = re.findall(r"\(|\)|\[|\]|,|<>|!=|==|=|[A-Za-z_][A-Za-z_.0-9]*", text)
        self.i = 0
        self.value = None if value is MISSING else value
        self.aql = aql

    def _peek(self) -> str | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def _next(self) -> str:
        token = self.tokens[self.i]
        self.i += 1
        return token

    def parse(self) -> bool | None:
        result = self._or()
        assert self.i == len(self.tokens), f"unparsed: {self.tokens[self.i:]}"
        return result

    def _or(self) -> bool | None:
        left = self._and()
        while self._peek() == "OR":
            self._next()
            left = _or(left, self._and())
        return left

    def _and(self) -> bool | None:
        left = self._not()
        while self._peek() == "AND":
            self._next()
            left = _and(left, self._not())
        return left

    def _not(self) -> bool | None:
        if self._peek() == "NOT":
            self._next()
            return _not(self._not())
        return self._compare()

    def _compare(self) -> bool | None:
        left = self._atom()
        op = self._peek()
        if op in ("=", "==", "<>", "!="):
            self._next()
            right = self._atom()
            equal = _eq(left, right)
            if self.aql and (left is None or right is None):      # AQL compares null as a value: null == null, null != false
                equal = left is None and right is None
            return equal if op in ("=", "==") else _not(equal)
        if op == "IN":
            self._next()
            assert self._next() == "["
            items = []
            while self._peek() != "]":
                items.append(self._atom())
                if self._peek() == ",":
                    self._next()
            self._next()
            return _in(left, items)
        if op == "IS":
            self._next()
            assert self._next() == "NULL"
            return left is None
        return left

    def _atom(self) -> Any:  # noqa: ANN401
        token = self._next()
        if token == "(":
            inner = self._or()
            assert self._next() == ")"
            return inner
        if token == "coalesce":
            assert self._next() == "("
            first = self._atom()
            assert self._next() == ","
            second = self._atom()
            assert self._next() == ")"
            return second if first is None else first
        if token in ("true", "false"):
            return token == "true"
        if token == "null":
            return None
        if token.endswith((".isDeleted", ".isPlaceholder")):
            return self.value
        raise AssertionError(f"unknown token {token!r}")


def _kept(text: str, value: Any, *, aql: bool = False) -> bool:  # noqa: ANN401
    """WHERE keeps a row only when the predicate is true (null drops it)."""
    return _Parser(text, value, aql=aql).parse() is True


def _live_forms() -> dict[str, tuple[str, bool]]:
    return {
        "cypher": (cypher_record_visibility("r", RecordVisibility.LIVE), False),
        "cypher flat": (cypher_record_visibility_flat("r", RecordVisibility.LIVE), False),
        "aql": (aql_record_visibility("r", RecordVisibility.LIVE), True),
    }


@pytest.mark.parametrize("form", list(_live_forms()))
@pytest.mark.parametrize("value", STORED, ids=lambda v: "missing" if v is MISSING else repr(v))
def test_a_live_predicate_keeps_exactly_the_records_python_calls_live(form: str, value: Any) -> None:  # noqa: ANN401
    text, aql = _live_forms()[form]
    record = {} if value is MISSING else {"isDeleted": value}
    assert _kept(text, value, aql=aql) is is_live_record(record), f"{form}: {text}"


@pytest.mark.parametrize("value", STORED, ids=lambda v: "missing" if v is MISSING else repr(v))
def test_the_trash_predicates_keep_exactly_the_deleted_records(value: Any) -> None:  # noqa: ANN401
    record = {} if value is MISSING else {"isDeleted": value}
    assert _kept(cypher_record_visibility("r", RecordVisibility.DELETED), value) is matches_visibility(record, RecordVisibility.DELETED)
    assert _kept(aql_record_visibility("r", RecordVisibility.DELETED), value, aql=True) is matches_visibility(record, RecordVisibility.DELETED)


@pytest.mark.parametrize("flag", [True, False], ids=["stubs only", "no stubs"])
@pytest.mark.parametrize("value", STORED, ids=lambda v: "missing" if v is MISSING else repr(v))
def test_the_placeholder_terms_treat_only_the_boolean_true_as_a_placeholder(flag: bool, value: Any) -> None:  # noqa: ANN401
    """The listing's placeholder term on each backend keeps a stub only for the boolean true; with the flag false it keeps every other value, a non-boolean included
    (``= false`` would drop it, which is what the Cypher term used to do)."""
    wanted = (value is True) == flag
    cypher = cypher_placeholder_filter("r", is_placeholder=flag).removeprefix("AND ")
    aql = aql_placeholder_filter("r", is_placeholder=flag).removeprefix("AND ")
    assert _kept(cypher, value) is wanted, cypher
    assert _kept(aql, value, aql=True) is wanted, aql


def test_no_flag_adds_no_term() -> None:
    assert cypher_placeholder_filter("r", is_placeholder=None) == aql_placeholder_filter("r", is_placeholder=None) == ""
