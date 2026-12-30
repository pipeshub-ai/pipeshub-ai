# ruff: noqa: ANN401
# Test doubles take and return whatever the code under test passes them.

"""Shared doubles for the table-purpose tests: a model that answers by schema and counts, a paid cache in memory, and the pod
side of a remote record (``RemotePaidCalls`` into the real endpoint app)."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.modules.parsers.excel.prompt_template import (
    CSVHeaderDetection,
    ExcelHeaderDetection,
    KeyedRowDescription,
    KeyedRowDescriptions,
    TableEnrichment,
    TableHeaders,
    TableSummaryHeaders,
)
from app.services.paid_cache.access import set_ambient_cache
from app.services.paid_cache.cache import PaidResultCache
from app.services.paid_calls.context import RemoteRecord, bound_remote_record
from tests.support.paid_cache import CountingModel, MemoryResultStore, record_in_flight
from tests.support.table_model import keyed_rows
from tests.unit.services.paid_calls.support import (
    Fabric,
    World,
    grant_context,
    make_world,
    remote_for,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

    from app.services.paid_calls.interface import RunRef
    from app.services.paid_calls.remote import RemotePaidCalls

ORG, REC = "org1", "rec1"
LOG = logging.getLogger("table-test")


NONE = object()
"""``Provider.behave`` returns this for "the model gave no usable answer" (the site gets ``None``)."""


@dataclass
class Provider:
    """Every provider request of a test, by the schema it asked for. ``behave`` may raise or return a replacement."""

    calls: list[str] = field(default_factory=list)
    behave: Any = None
    headers: list[str] = field(default_factory=lambda: ["a", "b"])

    @property
    def total(self) -> int:
        return len(self.calls)

    def answer(self, schema: type, messages: list) -> Any:
        self.calls.append(schema.__name__)
        if self.behave is not None:
            made = self.behave(schema, messages, len(self.calls))
            if made is NONE:
                return None
            if made is not None:
                return made
        rows = keyed_rows(messages)
        if schema is CSVHeaderDetection:
            return CSVHeaderDetection(has_headers=True, num_header_rows=1, confidence="high", reasoning="r")
        if schema is ExcelHeaderDetection:
            return ExcelHeaderDetection(has_headers=True, num_header_rows=1, confidence="high", reasoning="r")
        if schema is TableHeaders:
            return TableHeaders(headers=list(self.headers))
        if schema is TableSummaryHeaders:
            return TableSummaryHeaders(summary="A table.", headers=["a", "b"], header_row_count=0)
        if schema is TableEnrichment:
            return TableEnrichment(
                summary="A table.", headers=["a", "b"], header_row_count=0,
                descriptions=[KeyedRowDescription(key=k, description=f"row {n}") for n, (k, _r) in enumerate(rows)],
            )
        return KeyedRowDescriptions(descriptions=[KeyedRowDescription(key=k, description=f"row {n}") for n, (k, _r) in enumerate(rows)])


_STRUCTURED = "app.utils.streaming.invoke_with_structured_output_and_reflection"


def install_provider(monkeypatch: pytest.MonkeyPatch, provider: Provider) -> Provider:
    """The model every table site reaches: structured calls answer by schema, summaries answer text. Both are counted."""

    async def structured(_llm: Any, messages: list, schema: type, *_a: Any, **_k: Any) -> Any:
        # The stub replaces a guarded entry point: with the tripwire installed it keeps the guard, so a call that bypasses
        # ``PaidCalls`` still raises (and is recorded) instead of reaching the fake provider unseen.
        from app.services.paid_calls import tripwire

        if _STRUCTURED in tripwire._installed:
            tripwire._guard(_STRUCTURED)
        return provider.answer(schema, messages)

    async def summary(_llm: Any, _messages: list) -> Any:
        provider.calls.append("summary")
        if provider.behave is not None:
            made = provider.behave(str, _messages, len(provider.calls))
            if made is not None:
                return made
        return SimpleNamespace(content="A summary.", response_metadata={}, additional_kwargs={})

    monkeypatch.setattr("app.utils.streaming.invoke_with_structured_output_and_reflection", structured)
    monkeypatch.setattr("app.utils.table_enrichment.invoke_with_structured_output_and_reflection", structured)
    monkeypatch.setattr("app.services.paid_calls.table_sites.call_summary_model", summary)
    return provider


@contextmanager
def paid_cache(monkeypatch: pytest.MonkeyPatch, store: MemoryResultStore | None = None) -> Iterator[MemoryResultStore]:
    """One in-memory paid cache for every ``cached_model_call`` of the test (the pod's, if it made any, and core's)."""
    memory = store or MemoryResultStore()
    cache = PaidResultCache(memory)
    monkeypatch.setattr("app.services.paid_cache.access.paid_cache_for", lambda *_a, **_k: cache)
    set_ambient_cache(cache)
    try:
        yield memory
    finally:
        set_ambient_cache(None)


@contextmanager
def in_process(org: str = ORG, rec: str = REC) -> Iterator[None]:
    """The record as today's parser sees it: a model in hand and the record in flight."""
    with record_in_flight(org, rec):
        yield


@dataclass
class Remote:
    """The pod's side of a remote record against the real endpoint app."""

    world: World
    fabric: Fabric
    paid: RemotePaidCalls
    run: RunRef
    model: CountingModel

    @contextmanager
    def record(self) -> Iterator[RemoteRecord]:
        record = RemoteRecord(self.paid, self.run)
        with bound_remote_record(record):
            yield record


async def open_remote(
    *, plan: Any = None, model: CountingModel | None = None, jti: str = "jti1", counters: Any = None,
    world: World | None = None, **deploy: Any,
) -> Remote:
    """A run against a new endpoint, or against ``world`` (one endpoint and Redis shared by several runs)."""
    model = model or CountingModel("indexing")

    async def table_model(_config: Any, _org: str) -> Any:
        return model

    world = world or make_world(plan=plan, table_model=table_model, counters=counters)
    fabric = Fabric({"core": world.app})
    paid = remote_for(fabric, **deploy)
    run = await paid.open_run(grant_context(jti=jti, plan=plan), orphan={})
    return Remote(world, fabric, paid, run, model)
