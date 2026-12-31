"""Conditions and aggregates a module adds to the record query: an internal
extension hook, subject to change, and not part of the domain-pack contract.

The record query's own conditions and aggregates are fixed. A module that
knows more about some records (how they relate beyond their stored fields, or
a figure computed over many of them) adds a condition or an aggregate here
instead of a branch in the engine. The engine never learns what one means:

- an added condition resolves, before the scan, to the record query's own
  conditions and/or a walk down the stored hierarchy from roots it names; the
  engine runs the walk and prunes it at every record the user cannot open, so
  an added condition can never widen what a user sees;
- an added aggregate computes a value from the rows the access check
  admitted, and renders it.

Modules are named in ``edition_config.record_query_extensions`` as
``"package.module:ATTRIBUTE"`` paths, read on first use: edition_config is
imported by modules this one imports. With none, the record query is exactly
its own.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Protocol

from app.services.graph_db.common.containment import CONTAINMENT_RELATIONS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from pydantic import BaseModel

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.evaluate import Row
    from app.modules.retrieval.record_query.membership import ConnectorDeclaration
    from app.modules.retrieval.record_query.model import Condition, RecordQuery

logger = logging.getLogger(__name__)

# Levels below a root a walk may count; a deeper walk is cut, and says so.
MAX_WALK_DEPTH = 8
# Records one walk reads; a walk stopped here reports its count as approximate.
MAX_WALK_NODES = 20_000


class ConditionNotRunnable(ValueError):
    """An added condition cannot be answered as asked; the message is fixed text that says what to ask instead."""


@dataclass(frozen=True)
class Walk:
    """Records below ``root_ids`` that count: the records a root links to over
    ``link_relations`` (one hop; none by default), then the records those and
    the roots contain (children and attachments), entering only records of ``record_types``, at
    most ``depth`` levels down. A record of any type outside ``record_types``
    ends the walk there."""

    root_ids: tuple[str, ...]
    record_types: frozenset[str]
    depth: int = MAX_WALK_DEPTH
    link_relations: tuple[str, ...] = ()
    # "out" (root -> member), "in" (member -> root) or "any": the direction of the link hop.
    link_direction: str = "any"
    # False: the records the roots themselves contain are not members; only what the link hop reaches, and below it.
    root_children: bool = True
    max_nodes: int = MAX_WALK_NODES
    # The containment relations the walk follows below the roots. A folder synced under a page is the page's child,
    # not its attachment, so a walk for attachments follows ``ATTACHMENT`` alone.
    relations: tuple[str, ...] = CONTAINMENT_RELATIONS


@dataclass(frozen=True)
class Resolution:
    """What an added condition stands for. A record must meet every one of
    ``conditions`` and, with a ``walk``, be one the walk reached. Neither:
    the condition matches nothing, as for an id that names nothing.
    ``note`` is the module's own, handed back when it renders its line."""

    conditions: tuple[Condition, ...] = ()
    walk: Walk | None = None
    note: Any = None
    # A condition the engine counts among the query's matched records after the
    # scan, handed back to ``summary`` as ``counted``; None counts nothing.
    count_where: Condition | None = None
    counted: int | None = None
    # A fixed line that withholds "exact" from the answer: always, or with ``when_empty`` only when the walk
    # reached no record the user can open.
    qualifier: str | None = None
    when_empty: bool = False

    @property
    def matches_nothing(self) -> bool:
        return not self.conditions and self.walk is None


@dataclass(frozen=True)
class WalkSummary:
    """What a walk counted, over records the user can open only: how many it
    reached, how many levels deep, whether readable records lie below the
    depth bound, and whether a bound stopped the walk or its access check."""

    items: int = 0
    levels: int = 0
    depth: int = MAX_WALK_DEPTH
    deeper: bool = False
    approximate: bool = False


@dataclass(frozen=True)
class ResolveContext:
    """What an added condition may use to resolve: ``read_rows`` returns the
    record query rows of those ids the user can open (an id they cannot open
    is left out, never told apart from one that names nothing)."""

    context: EntityAccessContext
    read_rows: Callable[[list[str]], Awaitable[list[Row]]]
    query_id: str = ""
    # The connector declarations of those of these connector ids the user may use (``membership``).
    declarations: Callable[[list[str]], Awaitable[Mapping[str, ConnectorDeclaration]]] | None = None


class ConditionExtension(Protocol):
    """A condition written ``{"<name>": value}`` in the top-level where list."""

    name: str
    # What a where item's value parses into; a validation error is the model's to fix.
    model: type[BaseModel]
    # The text the find_records description gives it, beside the other conditions.
    description: str

    async def resolve(self, value: BaseModel, ctx: ResolveContext) -> Resolution: ...

    def record_ids(self, value: BaseModel) -> list[str]:
        """The record ids ``value`` names, so shortened ids can be resolved in place."""
        ...

    def with_record_ids(self, value: BaseModel, ids: list[str]) -> BaseModel: ...

    def summary(self, value: BaseModel, resolution: Resolution, walk: WalkSummary | None) -> str | None:
        """One result line saying what the condition counted, or None."""
        ...


class AggregateExtension(Protocol):
    """An aggregate written ``{"op": "<op>", "field": ...}``: a value the record
    query's own count, sum, min, max and avg cannot give, computed over the rows
    the access check admitted."""

    op: str
    description: str

    def check_field(self, field_name: str | None) -> None:
        """Raise ValueError naming what ``field`` may be."""
        ...

    def compute(self, query: RecordQuery, rows: list[Row], *, grouped: bool) -> Any:  # noqa: ANN401
        """The value over ``rows``; ``grouped`` for one group's rows."""
        ...

    def render(self, value: Any, kind: str, *, grouped: bool) -> list[str]:  # noqa: ANN401
        """Result lines for ``value``; ``kind`` is "exact" or "approximate"."""
        ...


@dataclass(frozen=True)
class RecordQueryExtension:
    conditions: tuple[ConditionExtension, ...] = ()
    aggregates: tuple[AggregateExtension, ...] = ()


@dataclass(frozen=True)
class Registry:
    conditions: dict[str, ConditionExtension] = field(default_factory=dict)
    aggregates: dict[str, AggregateExtension] = field(default_factory=dict)


def _load(path: str) -> RecordQueryExtension:
    module, _, attribute = path.partition(":")
    return getattr(importlib.import_module(module), attribute)


@lru_cache(maxsize=1)
def registry() -> Registry:
    """Every added condition and aggregate, by name; a name taken twice, or
    one the record query has, fails loudly rather than shadowing."""
    from app import edition_config
    from app.modules.retrieval.record_query.model import (
        BUILTIN_AGGREGATES,
        BUILTIN_CONDITION_KEYS,
    )

    out = Registry()
    for path in getattr(edition_config, "record_query_extensions", ()) or ():
        ext = _load(path)
        for cond in ext.conditions:
            if cond.name in out.conditions or cond.name in BUILTIN_CONDITION_KEYS:
                raise ValueError(f"record query condition {cond.name!r} is declared twice")
            out.conditions[cond.name] = cond
        for agg in ext.aggregates:
            if agg.op in out.aggregates or agg.op in BUILTIN_AGGREGATES:
                raise ValueError(f"record query aggregate {agg.op!r} is declared twice")
            out.aggregates[agg.op] = agg
        logger.debug("record query extension %s: conditions=%s aggregates=%s", path,
                      [c.name for c in ext.conditions], [a.op for a in ext.aggregates])
    return out


__all__ = [
    "MAX_WALK_DEPTH",
    "MAX_WALK_NODES",
    "ConditionNotRunnable",
    "AggregateExtension",
    "ConditionExtension",
    "RecordQueryExtension",
    "Registry",
    "Resolution",
    "ResolveContext",
    "Walk",
    "WalkSummary",
    "registry",
]
