"""What one search may read: the scope a search with filters computes before it queries the vector index.

``RetrievalService.allowed_scope`` computes a ``Scope``; ``search_with_filters`` reads every field it needs from it.
Under people (``record_level``) one tool call shares one computation per key through ``ScopeFlights``: the
content searches of that call then read the same map with one set of graph reads.

A flight is its own task, so a waiter that is cancelled never cancels the computation another search still waits for.
``ScopeFlights.cancel_all`` stops what is left when the tool call ends.

The computation has no side effects a search reports: the content search notes the route and the access notices from
the ``Scope`` once it has it (``trace_path``, ``early_notices``), so a shared scope never notes them twice.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.modules.retrieval.selection_scope import SelectionScope
    from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
    from harness_core.knowledge.publications import Publication


@dataclass(frozen=True)
class Scope:
    """The scope of one search. ``early`` is the response to return instead of searching (too broad, permission
    check unavailable, nothing reachable, no match), with ``early_notices`` to note when it is returned."""

    filters: Mapping[str, Any] = field(default_factory=dict)
    selection: SelectionScope | None = None
    scopes: tuple[SelectionScope, ...] = ()
    containers: AccessibleContainers | None = None
    use_containers: bool = False
    # vrid -> recordId as the enumeration names it, before any access check; under people, the record that
    # decides each vrid the reader may read, before the entity and people narrowing (never an unchecked copy).
    accessible: Mapping[str, str] = field(default_factory=dict)
    user: Mapping[str, Any] | None = None
    published_via: Mapping[str, Publication] = field(default_factory=dict)
    publication_scope: Any = None  # retrieval_service._PublicationScope
    notice_apps: tuple[dict[str, Any], ...] = ()
    record_level: bool = False
    entity_filtered: bool = False
    people_filtered: bool = False
    narrowed_tool_vrids: tuple[str, ...] | None = None
    memo_key: tuple = ()
    trace_path: tuple[str, bool] | None = None
    # vrid -> the record that decides it (the smallest copy that passed the enumeration and the reader check, and,
    # delegated, the caller's), after the entity and people narrowing, under people only; None otherwise. Every later decision and the vector query read it,
    # so a record the enumeration admits but the reader cannot read never decides an answer or takes a top-k place.
    checked: Mapping[str, str] | None = None
    # A search under people on a caller's behalf: each hit is checked for the caller again when it is cited, as a
    # publication scope's caller is (the engine checked them when it decided; access may change in between).
    caller_checked: bool = False
    # Under people, the person refs the engine matched (``resolve_people_refs``), for the records the search's scope
    # misses (a record a hit links to that was not indexed when the scope was read). None otherwise.
    people_refs: tuple[Mapping[str, Any], ...] | None = None
    early: Mapping[str, Any] | None = None
    early_notices: tuple[dict[str, str], ...] = ()

    @property
    def allowed(self) -> dict[str, str] | None:
        """vrid -> recordId of every record this scope admits after the entity and people narrowing, or None when
        the containers decide (no map is built). Empty means nothing is allowed. Under people it is
        ``checked``: each vrid names the record that decides it, never one the reader cannot read."""
        if self.use_containers:
            return None
        if self.checked is not None:
            return dict(self.checked)
        if self.narrowed_tool_vrids is not None:
            return {v: self.accessible[v] for v in self.narrowed_tool_vrids if v in self.accessible}
        return dict(self.accessible)


def _canonical(value: Any) -> Any:  # noqa: ANN401
    """Lists sorted and de-duplicated, empty values dropped, at every depth: two spellings of one filter are one key."""
    if isinstance(value, dict):
        out = {str(k): _canonical(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, [], {}, "")}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_canonical(v) for v in value]
        items = [v for v in items if v not in (None, [], {}, "")]
        unique = {json.dumps(v, sort_keys=True, separators=(",", ":")): v for v in items}
        return [unique[k] for k in sorted(unique)]
    return value


def scope_key(
    *,
    org_id: str,
    user_id: str,
    caller_user_id: str | None,
    people_self_user_id: str | None,
    filter_groups: Mapping[str, Any] | None,
    time_range: Mapping[str, Any] | None,
    virtual_record_ids: list[str] | None,
) -> str:
    """The canonical JSON key of one scope computation: who reads (the reader, the caller and the token user ``self``
    names), every filter group, the dates and the tool's own record ids. An empty list of ids narrows nothing, as in
    the search, so it keys like none."""
    payload = {
        "org": org_id, "reader": user_id, "caller": caller_user_id or None, "self": people_self_user_id or None,
        # An empty people list asks for the record-level scope; the canonical filters drop it, so key its presence.
        "people_present": filter_groups is not None and filter_groups.get("people") is not None,
        "filters": _canonical(dict(filter_groups or {})),
        "time_range": _canonical(dict(time_range or {})),
        "vrids": sorted(set(virtual_record_ids or ())),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


class ScopeFlights:
    """One scope computation per key for the length of one tool call (``execute_search``), created there and passed
    down explicitly, never through a context variable."""

    def __init__(self) -> None:
        self._flights: dict[str, asyncio.Task[Scope]] = {}

    def __len__(self) -> int:
        return len(self._flights)

    async def get(self, key: str, compute: Callable[[], Awaitable[Scope]]) -> Scope:
        """The scope for ``key``, computed once. Waiters are shielded: cancelling one leaves the computation running
        for the others; a failed computation raises to every waiter."""
        task = self._flights.get(key)
        if task is None:
            task = spawn_in_request(compute())
            self._flights[key] = task
        return await asyncio.shield(task)

    async def cancel_all(self) -> None:
        """Stop every computation still running (an early return left it without a waiter)."""
        running = [t for t in self._flights.values() if not t.done()]
        for task in running:
            task.cancel()
        for task in self._flights.values():
            if task.done() and not task.cancelled():
                task.exception()  # retrieved: a failure nobody awaited is not reported as lost
        if running:
            await asyncio.gather(*running, return_exceptions=True)


def frozen_scope(**fields: Any) -> Scope:  # noqa: ANN401
    """A ``Scope`` whose maps cannot be changed by one reader under another."""
    for name in ("filters", "accessible", "published_via", "checked"):
        if name in fields and fields[name] is not None:
            fields[name] = MappingProxyType(dict(fields[name]))
    for name in ("scopes", "notice_apps", "early_notices"):
        if name in fields and fields[name] is not None:
            fields[name] = tuple(fields[name])
    if fields.get("narrowed_tool_vrids") is not None:
        fields["narrowed_tool_vrids"] = tuple(fields["narrowed_tool_vrids"])
    if fields.get("early") is not None:
        fields["early"] = MappingProxyType(dict(fields["early"]))
    return Scope(**fields)


__all__ = ["Scope", "ScopeFlights", "frozen_scope", "is_record_level", "scope_key"]


def is_record_level(filter_groups: Mapping[str, Any] | None) -> bool:
    """Whether a search with these filter groups carries people (present, even empty)."""
    groups = filter_groups or {}
    return "people" in groups and groups["people"] is not None
