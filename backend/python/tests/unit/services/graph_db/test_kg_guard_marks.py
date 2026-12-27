"""The kg guard's answer before a graph write: whether the unit counts as one that wrote the graph without asking the capture trigger.

A writer the registry lists as one the kg does not project (the record index's resolved values) leaves the answer to the trigger's mark,
so a unit of only such writes is not projected for nothing; any other writer, classified or not, marks the unit at once.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.core.org_context import for_org
from app.services.graph_db.postgres.kg import guard
from app.services.graph_db.postgres.kg.registry import NO_PROJECTION, PROJECTED, WRITERS
from app.services.graph_db.postgres.provider import PostgresGraphProvider

PROJECTING = next(name for name, (kind, _) in WRITERS.items() if kind == PROJECTED)


@pytest.mark.parametrize(("stack", "marks"), [
    (("write_resolved_values",), False),
    ((PROJECTING,), True),
    ((PROJECTING, "write_resolved_values"), True),
    (("write_resolved_values", PROJECTING), True),
    (("a_method_nobody_classified",), True),
    ((), True),
])
def test_only_writers_the_kg_does_not_project_leave_the_mark_to_the_trigger(stack: tuple[str, ...], marks: bool,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    assert WRITERS["write_resolved_values"][0] == NO_PROJECTION
    monkeypatch.delenv("PG_KG_GUARD", raising=False)
    token = guard.current_writer.set(stack)
    try:
        assert guard.check(None, "UPDATE graph.nodes SET rv = NULL") is marks  # type: ignore[arg-type]
    finally:
        guard.current_writer.reset(token)


async def test_the_group_stamp_after_a_generic_write_runs_as_that_writer() -> None:
    """The stamp writes graph.nodes itself: without the writer's name the guard refuses it in strict mode, after the write has committed."""
    provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
    provider._validator = MagicMock()
    seen: list[tuple[str, ...]] = []

    async def written(*_a: object, **_k: object) -> list[str]:
        return ["r1"]

    async def stamp(*_a: object) -> None:
        seen.append(guard.current_writer.get())

    provider._q, provider._stamp_record_group_keys = written, stamp
    with for_org("org-1", job="t"):
        assert await provider.compare_and_set_nodes("records", "version", [("r1", {"recordGroupId": "g1"}, 1)]) == ["r1"]
    assert seen == [("compare_and_set_nodes",)]
