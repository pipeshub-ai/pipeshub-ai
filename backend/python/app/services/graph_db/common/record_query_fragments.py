"""The record query's store fragments: one builder per query dialect behind one
protocol. See ``docs/record-query.md``.

A provider asks its dialect's builder for the text of a rule instead of spelling
the rule inline, so the rule reads the same on every store and a store
difference stays a per-dialect constant here, never a store-name branch in
shared code. A builder only builds text; the provider binds parameters and runs
the query.

Two kinds of fragment, by what the query that uses them returns:

- a **key fragment** narrows a scan (candidates, a walk, a prune). The scan runs
  over records the asker may not read, so a query built from key fragments
  returns record ids and sort keys only, never a property of a record;
- a **fact fragment** reads record facts (field values, names, people, links).
  It takes ``admitted: AdmittedIds``, required: the access check's proof for
  exactly the ids it reads, so no fact is read for a record the check has not
  admitted.

Access is decided once, by the access check (``entity_permissions.admit``); no
fragment here re-states who may read what.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.record_visibility import (
    aql_live_record,
    cypher_live_record,
    sql_live_record,
)

if TYPE_CHECKING:
    from app.modules.retrieval.entity_permissions import AdmittedIds


class Dialect(str, Enum):
    CYPHER = "cypher"
    AQL = "aql"
    SQL = "sql"


class FragmentKind(str, Enum):
    KEYS = "keys"
    FACTS = "facts"


@dataclass(frozen=True)
class FactScope:
    """The clause that binds ``alias`` to each admitted record, and the
    parameters it needs (only the admitted ids)."""

    text: str
    params: dict[str, Any]


@runtime_checkable
class RecordQueryFragments(Protocol):
    """The fragments every dialect builds. ``KINDS`` names each method's kind; a
    fact fragment takes ``admitted`` keyword only, never defaulted."""

    dialect: Dialect
    KINDS: dict[str, FragmentKind]

    def live_record(self, alias: str) -> str:
        """Key fragment: ``alias`` is a record that is not in the trash."""
        ...

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        """Fact fragment: ``alias`` is each admitted record, from the ids bound as ``param``."""
        ...


_KINDS: dict[str, FragmentKind] = {"live_record": FragmentKind.KEYS, "admitted_records": FragmentKind.FACTS}


def _ids(admitted: AdmittedIds) -> list[str]:
    # Imported here: the access module imports this package's helpers. Whoever holds a proof has it loaded.
    from app.modules.retrieval.entity_permissions import AdmittedIds

    if not isinstance(admitted, AdmittedIds):
        raise TypeError("a fact fragment needs the access check's AdmittedIds")
    return list(admitted.ids)


_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SQL_PLACEHOLDER = re.compile(r"\$[1-9][0-9]*")


def _checked(name: str, form: re.Pattern[str] = _IDENTIFIER) -> str:
    """``name`` as a query names an alias or a parameter: the only text a fragment puts into a statement, so it is
    checked here rather than trusted from the caller."""
    if not isinstance(name, str) or not form.fullmatch(name):
        raise ValueError("a fragment's alias or parameter must be a plain identifier")
    return name


# Filled with checked identifiers only (``_checked``); the ids are bound as the parameter, never written in.
_CYPHER_ADMITTED = "UNWIND $<param> AS <alias>_id WITH DISTINCT <alias>_id MATCH (<alias>:Record {id: <alias>_id})"


class CypherFragments:
    dialect = Dialect.CYPHER
    KINDS = _KINDS

    def live_record(self, alias: str) -> str:
        return cypher_live_record(_checked(alias))

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        ids = _ids(admitted)
        text = _CYPHER_ADMITTED.replace("<param>", _checked(param)).replace("<alias>", _checked(alias))
        return FactScope(text, {param: ids})


class AqlFragments:
    dialect = Dialect.AQL
    KINDS = _KINDS

    def live_record(self, alias: str) -> str:
        return aql_live_record(_checked(alias))

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        ids = _ids(admitted)
        alias, param = _checked(alias), _checked(param)
        return FactScope(f"FOR {alias}_id IN @{param} "
                         f"LET {alias} = DOCUMENT({CollectionNames.RECORDS.value}, {alias}_id) "
                         f"FILTER {alias} != null", {param: ids})


class SqlFragments:
    """Over ``graph.nodes`` rows; ``param`` is the caller's placeholder (``$2``)."""

    dialect = Dialect.SQL
    KINDS = _KINDS

    def live_record(self, alias: str) -> str:
        return sql_live_record(_checked(alias))

    def admitted_records(self, alias: str, param: str, *, admitted: AdmittedIds) -> FactScope:
        ids = _ids(admitted)
        alias, param = _checked(alias), _checked(param, _SQL_PLACEHOLDER)
        return FactScope(f"{alias}.coll = '{CollectionNames.RECORDS.value}' AND {alias}.id = ANY({param}::text[])",
                         {param: ids})


FRAGMENTS: dict[Dialect, RecordQueryFragments] = {
    b.dialect: b for b in (CypherFragments(), AqlFragments(), SqlFragments())
}


def fragments_for(dialect: Dialect) -> RecordQueryFragments:
    """The builder for ``dialect``."""
    return FRAGMENTS[Dialect(dialect)]


__all__ = [
    "FRAGMENTS",
    "AqlFragments",
    "CypherFragments",
    "Dialect",
    "FactScope",
    "FragmentKind",
    "RecordQueryFragments",
    "SqlFragments",
    "fragments_for",
]
