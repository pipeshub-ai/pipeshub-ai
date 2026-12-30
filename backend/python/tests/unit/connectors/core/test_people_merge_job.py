"""The people merge job's grouping and pacing, against an in-memory store: which nodes form one account, which
survives, that a run stops at its limit with its work so far kept, and that one failing group does not stop the
others. The store contract runs on three stores in ``tests/integration/graph_db/people_merge_support.py``."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor import people_merge_job
from app.connectors.core.base.data_processor.people_merge_job import (
    merge_namespace_people,
    run_people_merge,
)
from app.services.graph_db.common.people_merge import (
    MERGED_KEY_PREFIX,
    merged_key,
    plan_mark,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import pytest


class _Graph:
    """Persons by id: (source key, created, email). ``edges``: person id -> edge count."""

    def __init__(self, people: dict[str, tuple[str, int | None] | tuple[str, int | None, str | None]], apps: list[dict]) -> None:
        self.people = {i: {"sourceKey": v[0], "createdAtTimestamp": v[1], "email": v[2] if len(v) > 2 else None}
                       for i, v in people.items()}
        self.apps = apps
        self.edges: dict[str, int] = {}
        self.marks: list[tuple[str, list[str], str]] = []
        self.calls: list[str] = []

    def _row(self, pid: str) -> dict[str, Any]:
        return {"id": pid, **self.people[pid]}

    async def get_org_apps(self, org_id: str, **_: object) -> list[dict]:
        self.calls.append("get_org_apps")
        return self.apps

    async def get_people_by_source_key_range(self, org_id: str, prefix: str, *, after_key: str = "", limit: int = 500) -> list[dict]:
        self.calls.append("range")
        rows = sorted((self._row(i) for i, p in self.people.items()
                       if p["sourceKey"].startswith(prefix) and p["sourceKey"] > max(after_key, prefix)),
                      key=lambda r: r["sourceKey"])
        return rows[:limit]

    async def get_people_by_source_keys(self, org_id: str, source_keys: list[str]) -> list[dict]:
        return [self._row(i) for i, p in sorted(self.people.items()) if p["sourceKey"] in source_keys]

    async def mark_people_merged(self, org_id: str, into_id: str, from_ids: list[str], *, source_key: str,
                                 holder_id: str | None) -> dict | None:
        self.marks.append((into_id, sorted(from_ids), source_key))
        plan = plan_mark(into_id, from_ids, source_key=source_key, holder_id=holder_id,
                         persons={i: p for i, p in self.people.items() if i in {into_id, *from_ids} or p["sourceKey"] == source_key})
        if plan is None or not plan.writes:
            return None if plan is None else plan.result()
        for f in plan.marked:
            self.people[f].update(sourceKey=merged_key(into_id, f),
                                  updatedAtTimestamp=get_epoch_timestamp_in_ms())
        self.people[into_id]["sourceKey"] = source_key
        return plan.result()

    async def get_document(self, document_key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        person = self.people.get(document_key)
        return {"_key": document_key, "orgId": "org", **person} if person else None

    async def move_merged_person_relations(self, org_id: str, from_id: str, into_id: str, *, limit: int) -> int | None:
        moved = min(self.edges.get(from_id, 0), limit)
        self.edges[from_id] = self.edges.get(from_id, 0) - moved
        self.edges[into_id] = self.edges.get(into_id, 0) + moved
        return moved

    async def delete_merged_person(self, org_id: str, person_id: str) -> bool:
        if self.edges.get(person_id) or not self.people[person_id]["sourceKey"].startswith(MERGED_KEY_PREFIX):
            return False
        del self.people[person_id]
        return True


# The types as the connector factory stores them.
APPS = [{"_key": "jira", "type": "Jira"}, {"_key": "conf", "type": "Confluence"}, {"_key": "dc", "type": "Jira Data Center"},
        {"_key": "jira2", "type": "Jira"}]


async def test_nodes_of_one_account_fold_into_the_oldest() -> None:
    graph = _Graph({"a": ("jira:acc-1", 30), "b": ("conf:acc-1", 10), "c": ("jira2:acc-1", None),
                    "d": ("dc:acc-1", 1), "e": ("other:acc-1", 1)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    # Data Center and a connector outside the namespace are never grouped; a missing time sorts last.
    assert graph.marks == [("b", ["a", "c"], "atlassian-cloud:acc-1")]
    assert (run.groups, run.folded, run.rekeyed, run.complete) == (1, 2, 1, True)
    assert graph.people["d"]["sourceKey"] == "dc:acc-1" and graph.people["e"]["sourceKey"] == "other:acc-1"


async def test_the_node_already_under_the_namespace_key_survives() -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "z": ("atlassian-cloud:acc-1", 99)}, APPS)
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == [("z", ["a"], "atlassian-cloud:acc-1")]


async def test_a_node_with_an_email_survives_and_is_never_folded() -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "z": ("atlassian-cloud:acc-1", 2), "m": ("conf:acc-1", 50, "m@example.com"),
                    "n": ("jira2:acc-1", 60, "n@example.com")}, APPS)
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks[0] == ("m", ["a", "z"], "atlassian-cloud:acc-1")
    assert graph.people["n"]["sourceKey"] == "jira2:acc-1"       # another email: left as it is


class _OnePerKey(_Graph):
    """A lookup by key answers its lowest id, as on PostgreSQL."""

    async def get_people_by_source_keys(self, org_id: str, source_keys: list[str]) -> list[dict]:
        first: dict[str, dict] = {}
        for row in await super().get_people_by_source_keys(org_id, source_keys):
            first.setdefault(row["sourceKey"], row)
        return list(first.values())


async def test_the_second_holder_of_a_key_folds_when_the_first_is_kept() -> None:
    graph = _OnePerKey({"z": ("atlassian-cloud:acc-1", 1, "z@example.com"), "a": ("conf:acc-1", 2, "a@example.com"),
                        "b": ("conf:acc-1", 3), "c": ("jira:acc-1", 4, "c@example.com"), "d": ("jira:acc-1", 5)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == [("z", ["b"], "atlassian-cloud:acc-1"), ("z", ["d"], "atlassian-cloud:acc-1")]
    assert (run.folded, run.blocked, run.failed) == (2, 0, 0)


async def test_a_holder_folded_since_its_page_was_read_is_not_tried_again() -> None:
    """The first of the two folds both; the page still names the second under its old key."""
    graph = _Graph({"z": ("atlassian-cloud:acc-1", 1), "a": ("conf:acc-1", 2), "b": ("conf:acc-1", 3)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == [("z", ["a", "b"], "atlassian-cloud:acc-1")]
    assert (run.folded, run.blocked) == (2, 0)


async def test_a_holder_folded_beside_another_that_stays_is_not_counted_as_blocked() -> None:
    """The page names ``b`` first. Its turn folds ``a``, the lower id, and ``b`` stays under the key for its email. ``a``'s turn finds the
    key still held, by ``b``."""
    graph = _OnePerKey({"z": ("atlassian-cloud:acc-1", 1, "z@example.com"), "b": ("conf:acc-1", 2, "b@example.com"), "a": ("conf:acc-1", 3)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == [("z", ["a"], "atlassian-cloud:acc-1")]
    assert (run.folded, run.blocked, run.failed) == (1, 0, 0)


async def test_an_account_id_with_a_colon_is_one_account() -> None:
    graph = _Graph({"a": ("jira:557058:abc", 1), "b": ("conf:557058:abc", 2), "c": ("conf:557058:abd", 2)}, APPS)
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == [("a", ["b"], "atlassian-cloud:557058:abc"), ("c", [], "atlassian-cloud:557058:abd")]


async def test_a_settled_namespace_reads_no_namespace_people(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_merge_job, "MERGE_PAGE", 2)
    graph = _Graph({f"p{i}": (f"atlassian-cloud:acc-{i}", i) for i in range(9)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == [] and run.groups == 0
    # The apps, a range per Cloud connector (three), one for the folded nodes.
    assert graph.calls == ["get_org_apps", "range", "range", "range", "range"]


async def test_a_group_that_cannot_change_is_not_written() -> None:
    graph = _Graph({"m": ("atlassian-cloud:acc-1", 1, "m@example.com"), "n": ("conf:acc-1", 2, "n@example.com")}, APPS)
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.marks == []


async def test_a_stop_requested_before_the_run_reads_nothing() -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud", should_stop=lambda: True)
    assert (graph.calls, graph.marks, run.complete) == ([], [], False)


async def test_a_stop_is_checked_between_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_merge_job, "MERGE_PAGE", 2)
    graph = _Graph({f"p{i}": (f"jira:acc-{i}", i) for i in range(9)}, APPS)
    run = await merge_namespace_people(graph, "org", "atlassian-cloud", should_stop=lambda: graph.calls.count("range") >= 1)
    assert (graph.calls, run.complete) == (["get_org_apps", "range"], False)


async def test_a_run_cut_by_its_time_limit_keeps_its_work_and_the_next_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_merge_job, "MERGE_PAGE", 2)
    graph = _Graph({f"p{i}": (f"jira:acc-{i}", i) for i in range(6)}, APPS)
    clock = {"t": 0.0}
    monkeypatch.setattr(people_merge_job.time, "monotonic", lambda: clock["t"])
    real = graph.get_people_by_source_key_range

    async def slow(*a: object, **kw: object) -> list[dict]:
        clock["t"] += people_merge_job.RUN_TIME_LIMIT_S * 0.3       # four reads use the whole budget
        return await real(*a, **kw)
    graph.get_people_by_source_key_range = slow
    first = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert not first.complete and 0 < first.rekeyed < 6
    clock["t"] = 0.0
    for _ in range(5):
        run = await merge_namespace_people(graph, "org", "atlassian-cloud")
        clock["t"] = 0.0
        if run.complete:
            break
    assert all(p["sourceKey"].startswith("atlassian-cloud:") for p in graph.people.values())


async def test_one_failing_group_does_not_stop_the_others(caplog: pytest.LogCaptureFixture) -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2), "c": ("jira:acc-2", 1), "d": ("conf:acc-2", 2)}, APPS)
    real = graph.mark_people_merged

    async def failing(org_id: str, into_id: str, *a: object, **kw: object) -> dict | None:
        if into_id == "a":
            raise ConnectionError("secret detail")
        return await real(org_id, into_id, *a, **kw)
    graph.mark_people_merged = failing
    with caplog.at_level(logging.WARNING):
        run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert graph.people["c"]["sourceKey"] == "atlassian-cloud:acc-2"
    assert run.failed == 1
    assert [r.getMessage() for r in caplog.records].count("people_merge.group_failed") == 1
    assert "secret detail" not in caplog.text


async def test_a_folded_node_is_emptied_in_batches_and_deleted_after_the_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(people_merge_job, "MOVE_BATCH", 2)
    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2)}, APPS)
    graph.edges["b"] = 5
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert (run.moved, graph.edges["a"]) == (5, 5)
    assert "b" in graph.people and run.waiting == 1      # within the grace
    graph.people["b"]["updatedAtTimestamp"] = 1      # long ago
    run = await merge_namespace_people(graph, "org", "atlassian-cloud")
    assert (run.deleted, run.waiting) == (1, 0) and "b" not in graph.people


async def test_the_job_is_off_and_a_sync_reads_and_writes_no_person() -> None:
    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2)}, APPS)
    assert people_merge_job.PEOPLE_MERGE_ENABLED is False
    assert await run_people_merge(SimpleNamespace(connector_name=Connectors.JIRA), graph, "org") is None
    # The job swallows store errors, so the proof is that the store saw no call at all.
    assert graph.calls == []
    assert graph.marks == []


async def test_the_job_runs_for_namespace_connectors_only_and_never_fails_the_sync(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(people_merge_job, "PEOPLE_MERGE_ENABLED", True)


    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2)}, APPS)
    assert await run_people_merge(SimpleNamespace(connector_name=Connectors.SLACK), graph, "org") is None
    assert graph.marks == []

    class _Down(_Graph):
        async def get_org_apps(self, org_id: str, **_: object) -> list[dict]:
            raise ConnectionError("store down")

    with caplog.at_level(logging.WARNING):
        assert await run_people_merge(SimpleNamespace(connector_name=Connectors.JIRA), _Down({}, APPS), "org") is None
    assert any(r.getMessage() == "people_merge.failed" for r in caplog.records)
    assert "store down" not in caplog.text


async def test_a_group_that_stays_blocked_is_counted_and_named_only_at_debug(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(people_merge_job, "PEOPLE_MERGE_ENABLED", True)
    graph = _Graph({"a": ("jira:acc-1", 1), "b": ("conf:acc-1", 2), "c": ("jira:acc-2", 1), "d": ("conf:acc-2", 2)}, APPS)
    real = graph.mark_people_merged

    async def refusing(org_id: str, into_id: str, from_ids: list[str], **kw: object) -> dict | None:
        # acc-1: the key's holder can be neither the survivor nor folded; acc-2: the other node holds a grant.
        return None if into_id == "a" else await real(org_id, into_id, [], **kw)
    graph.mark_people_merged = refusing
    with caplog.at_level(logging.DEBUG):
        run = await run_people_merge(SimpleNamespace(connector_name=Connectors.JIRA), graph, "org")
    assert run is not None and (run.blocked, run.folded, run.failed) == (2, 0, 0)
    lines = [r for r in caplog.records if r.getMessage() == "people_merge.group_blocked"]
    assert [(r.levelno, r.person_id) for r in lines] == [(logging.DEBUG, "a"), (logging.DEBUG, "c")]
    assert [r.blocked for r in caplog.records if r.getMessage() == "people_merge.run"] == [2]
