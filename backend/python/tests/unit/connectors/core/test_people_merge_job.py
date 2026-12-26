"""The people merge job's grouping, against an in-memory store: which nodes form one account, which survives, and
that a run stops at its limit and leaves the rest to the next. The store contract runs on three stores in
``tests/integration/graph_db/people_merge_support.py``."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from app.connectors.core.base.data_processor import people_merge_job
from app.connectors.core.base.data_processor.people_merge_job import (
    merge_namespace_people,
    run_people_merge,
)

if TYPE_CHECKING:
    import pytest


class _Graph:
    def __init__(self, people: dict[str, tuple[str, int | None]], apps: list[dict]) -> None:
        self.people = dict(people)
        self.apps = apps
        self.merges: list[tuple[str, list[str], str]] = []

    async def get_org_apps(self, org_id: str, **_: object) -> list[dict]:
        return self.apps

    async def get_people_by_source_key_prefixes(self, org_id: str, prefixes: list[str], *, after_id: str = "",
                                                limit: int = 500) -> list[dict]:
        rows = [{"id": i, "sourceKey": k, "createdAtTimestamp": c} for i, (k, c) in sorted(self.people.items())
                if i > after_id and any(k.startswith(p) for p in prefixes)]
        return rows[:limit]

    async def merge_people(self, org_id: str, into_id: str, from_ids: list[str], *, source_key: str) -> list[str]:
        self.merges.append((into_id, sorted(from_ids), source_key))
        for f in from_ids:
            self.people.pop(f, None)
        self.people[into_id] = (source_key, self.people[into_id][1])
        return list(from_ids)


APPS = [{"_key": "jira", "type": "JIRA"}, {"_key": "conf", "type": "CONFLUENCE"}, {"_key": "dc", "type": "JIRA DATA CENTER"},
        {"_key": "jira2", "type": "JIRA"}]


async def test_nodes_of_one_account_fold_into_the_oldest() -> None:
    graph = _Graph({"a": ("jira:acc-1", 30), "b": ("conf:acc-1", 10), "c": ("jira2:acc-1", None),
                    "d": ("dc:acc-1", 1), "e": ("other:acc-1", 1)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    # Data Center and a connector outside the namespace are never grouped; a missing time sorts last.
    assert graph.merges == [("b", ["a", "c"], "atlassian-cloud:acc-1")]
    assert (run.groups, run.folded, run.rekeyed, run.complete) == (1, 2, 1, True)


async def test_the_node_already_under_the_namespace_key_survives() -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "z": ("atlassian-cloud:acc-1", 99)}, APPS)
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.merges == [("z", ["a"], "atlassian-cloud:acc-1")]


async def test_an_account_id_with_a_colon_is_one_account() -> None:
    graph = _Graph({"a": ("jira:557058:abc", 1), "b": ("conf:557058:abc", 2), "c": ("conf:557058:abd", 2)}, APPS)
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.merges == [("a", ["b"], "atlassian-cloud:557058:abc"), ("c", [], "atlassian-cloud:557058:abd")]


async def test_a_settled_namespace_needs_no_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_merge_job, "MERGE_PAGE", 2)
    graph = _Graph({f"p{i}": (f"atlassian-cloud:acc-{i}", i) for i in range(5)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.merges == [] and run.groups == 0


async def test_a_stopped_run_leaves_the_rest_for_the_next() -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud", should_stop=lambda: True)
    assert (graph.merges, run.complete) == ([], False)


async def test_the_job_runs_for_namespace_connectors_only_and_never_fails_the_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from types import SimpleNamespace

    from app.config.constants.arangodb import Connectors

    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2)}, APPS)
    assert await run_people_merge(SimpleNamespace(connector_name=Connectors.SLACK), graph, "org") is None
    assert graph.merges == []

    class _Down(_Graph):
        async def get_org_apps(self, org_id: str, **_: object) -> list[dict]:
            raise ConnectionError("store down")

    with caplog.at_level(logging.WARNING):
        assert await run_people_merge(SimpleNamespace(connector_name=Connectors.JIRA), _Down({}, APPS), "org") is None
    assert any(r.getMessage() == "people_merge.failed" for r in caplog.records)
    assert "store down" not in caplog.text
