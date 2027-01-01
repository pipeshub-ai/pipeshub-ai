"""The recall check (``record_query/recall.py``): search hits the engine did
not match are judged on what the graph knows; a contradicting fact drops
one, a missing one makes it a possible match, never part of a total."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import recall
from app.modules.retrieval.record_query.evaluate import settle
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
)

CONTEXT = EntityAccessContext(
    org_id="org", user_key="u", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"zd"}),
    record_group_ids=frozenset(), app_names={"zd": "Zendesk"},
)


def _row(key: str, *, assignee: str | None = None, status: str | None = "OPEN", source: str = "ZENDESK",
         vid: str | None = None, title: str = "Secret title") -> dict[str, Any]:
    return {
        "_key": key, "recordName": title, "recordType": "TICKET", "connectorName": source, "connectorId": "zd",
        "virtualRecordId": vid or f"v-{key}", "createdAt": 1, "updatedAt": 1,
        "ticket": {"status": status} if status else None,
        "people": [{"role": "ASSIGNED_TO", "id": assignee, "name": assignee}] if assignee else [],
        "assigneeStated": assignee is not None,
        "organizations": [], "links": [],
    }


class _Graph:
    """The recall scan applies ``records`` and ``sources``, as a provider would."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {r["_key"]: r for r in rows}
        self.scans: list[dict[str, Any]] = []
        self.reads: list[list[str]] = []

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        self.scans.append(kw)
        pushed = kw["pushdown"]
        keys = [k for k in pushed["records"][0] if k in self.rows
                and ("sources" not in pushed or self.rows[k]["connectorName"] in pushed["sources"])]
        return RecordCandidates([CandidateKey(k, 1) for k in keys])

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        self.reads.append(list(record_ids))
        return [dict(self.rows[i]) for i in record_ids]


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


def _query(where: list[dict[str, Any]]) -> RecordQuery:
    query = RecordQuery.model_validate({"where": where})
    for cond in query.where:
        if hasattr(cond, "person") and cond.person.ids is None:
            cond.person.ids = ["ravi"]
    return query


def _result(query: RecordQuery, matched: set[str], matched_vids: set[str] = frozenset()) -> RecordQueryResult:
    return RecordQueryResult(total=len(matched), matched_ids=frozenset(matched),
                             matched_virtual_ids=frozenset(matched_vids), connector_ids=["zd"],
                             resolved_query=query)


def test_the_terms_are_names_values_and_mention_text_never_ids_or_filters() -> None:
    query = RecordQuery.model_validate({"where": [
        {"person": {"role": "assignee", "name": "ravi"}},
        {"person": {"ids": ["u-9", "me"]}},
        {"organization": {"ids": ["o-1"]}},
        {"field": "status", "in": ["IN_PROGRESS"]},
        {"field": "source", "in": ["ZENDESK"]},
        {"field": "created", "from": "2026-03-01", "to": "2026-03-31"},
        {"mentions": {"name": "Northwind", "amount": {"from": 50000, "currency": "USD"}, "percent": {"to": 0.15}}},
    ]})
    names = {"ravi": "Ravi Shankar", "u-9": "Ann Lee", "o-1": "Acme Corp"}
    assert recall.recall_terms(query, names) == [
        "Ravi Shankar", "Ann Lee", "Acme Corp", "in progress", "Northwind", "50000", "USD", "15%",
    ]
    assert recall.search_time_range(query) == {
        "source_created_after_ms": 1_772_323_200_000, "source_created_before_ms": 1_775_001_599_999,
    }


def test_a_content_state_is_a_filter_never_a_search_word() -> None:
    query = RecordQuery.model_validate({"where": [
        {"field": "content_state", "in": ["archived"]}, {"mentions": {"name": "roadmap"}},
    ]})
    assert recall.recall_terms(query, {}) == ["roadmap"]


def test_a_query_search_has_nothing_to_look_for_is_skipped() -> None:
    query = RecordQuery.model_validate({"where": [{"field": "source", "in": ["JIRA"]}]})
    assert recall.recall_terms(query, {}) == []
    assert recall.start_search(query, {}, lambda *_: None) is None  # type: ignore[arg-type,return-value]


async def test_a_hit_the_graph_contradicts_is_dropped_and_one_it_cannot_decide_is_possible(
    readable: set[str],
) -> None:
    rows = [
        _row("matched", assignee="ravi"),
        _row("other_assignee", assignee="ann"),     # a ticket may have several assignees: unknown, possible
        _row("no_assignee"),                        # no edge at all: unknown, possible
        _row("closed", status="CLOSED"),            # a status that differs: a miss
        _row("no_status", status=None),             # no field: unknown, possible
        _row("elsewhere", source="JIRA"),           # outside the source: the scan drops it
        _row("unreadable"),                         # the access check refuses it
        _row("copy", vid="v-matched"),              # another copy of a counted record
    ]
    readable.update(r["_key"] for r in rows if r["_key"] != "unreadable")
    query = _query([{"person": {"role": "assignee", "name": "Ravi"}}, {"field": "status", "in": ["OPEN"]},
                    {"field": "source", "in": ["ZENDESK"]}])
    graph = _Graph(rows)
    check = await recall.reconcile(graph, CONTEXT, _result(query, {"matched"}, {"v-matched"}),
                                   [r["_key"] for r in rows], correlation_id="q1")
    assert sorted(r["_key"] for r in check.possible) == ["no_assignee", "no_status", "other_assignee"]
    assert check.ran and check.dropped == 4
    (scan,) = graph.scans
    # Edges extraction writes are left to the evaluator, never to the scan.
    assert "people" not in scan["pushdown"] and scan["pushdown"]["sources"] == ["ZENDESK"]
    assert "unreadable" not in graph.reads[0] and "matched" not in scan["pushdown"]["records"][0]


async def test_a_hit_the_mention_did_not_find_is_possible(readable: set[str]) -> None:
    readable.add("r2")
    query = RecordQuery.model_validate({"where": [{"mentions": {"name": "Acme"}}]})
    query.where[0].resolve(frozenset({"r1"}))
    check = await recall.reconcile(_Graph([_row("r1"), _row("r2")]), CONTEXT, _result(query, {"r1"}), ["r1", "r2"])
    assert [r["_key"] for r in check.possible] == ["r2"]


async def test_a_hit_of_a_type_that_never_has_the_field_is_no_possible_match(readable: set[str]) -> None:
    file = {**_row("file"), "recordType": "FILE", "ticket": None}
    rows = [file, {**file, "_key": "mail", "recordType": "MAIL"}, _row("ticket")]
    readable.update(r["_key"] for r in rows)
    labels = {"field": "labels", "in": ["urgent"]}
    for where in ([labels], [{"not": labels}], [labels, {"organization": {"ids": ["o"]}}]):
        check = await recall.reconcile(_Graph(rows), CONTEXT, _result(_query(where), set()), [r["_key"] for r in rows])
        # A mail's labels are stored and not read, and the ticket was stored before they were: both may match.
        assert (sorted(r["_key"] for r in check.possible), check.dropped) == (["mail", "ticket"], 1), where
    check = await recall.reconcile(
        _Graph(rows), CONTEXT, _result(_query([{"any_of": [labels, {"organization": {"ids": ["o"]}}]}]), set()), ["file"])
    assert [r["_key"] for r in check.possible] == ["file"]


async def test_a_hit_that_may_still_match_by_a_person_the_graph_did_not_link_is_possible(readable: set[str]) -> None:
    """Labels are not kept of files, but search reads a missing person as not known, where a count reads a miss."""
    file = {**_row("file"), "recordType": "FILE", "ticket": None}
    readable.add("file")
    query = _query([{"any_of": [{"field": "labels", "in": ["urgent"]}, {"person": {"role": "assignee", "ids": ["ravi"]}}]}])
    assert settle(query.where, file).value is False
    check = await recall.reconcile(_Graph([file]), CONTEXT, _result(query, set()), ["file"])
    assert [r["_key"] for r in check.possible] == ["file"] and check.dropped == 0


async def test_the_log_carries_counts_and_the_correlation_id_never_content(
    readable: set[str], caplog: pytest.LogCaptureFixture,
) -> None:
    readable.add("no_assignee")
    query = _query([{"person": {"role": "assignee", "name": "Ravi"}}])
    with caplog.at_level(logging.INFO, logger=recall.logger.name):
        await recall.reconcile(_Graph([_row("no_assignee")]), CONTEXT, _result(query, set()), ["no_assignee"],
                               correlation_id="q-42")
    (line,) = [r.getMessage() for r in caplog.records if "recall" in r.getMessage()]
    assert "q-42" in line and "possible=1" in line and "'ZENDESK': 1" in line and "'person': 1" in line
    assert "Secret title" not in line and "Ravi" not in line


async def test_a_failed_or_late_search_never_fails_the_call() -> None:
    query = _query([{"person": {"role": "assignee", "name": "Ravi"}}])

    async def broken(text: str, time_range: Any) -> list[str]:  # noqa: ANN401
        raise RuntimeError("search down")

    async def slow(text: str, time_range: Any) -> list[str]:  # noqa: ANN401
        await asyncio.sleep(5)
        return []

    for search, deadline in ((broken, 1.0), (slow, 0.05)):
        task = recall.start_search(query, {"Ravi": "Ravi"}, search, deadline_seconds=deadline)
        check = await recall.finish_recall(_Graph([]), CONTEXT, _result(query, set()), task)
        assert check.failed and not check.ran


async def test_no_terms_is_reported_as_skipped() -> None:
    query = RecordQuery.model_validate({"where": []})
    check = await recall.finish_recall(_Graph([]), CONTEXT, _result(query, set()), None)
    assert check.skipped == "no_terms" and not check.ran


async def test_names_added_first_are_searched_for_and_none_added_is_nothing_to_search_for() -> None:
    seen: list[str] = []

    async def search(text: str, time_range: Any) -> list[str]:  # noqa: ANN401
        seen.append(text)
        return []

    query = RecordQuery.model_validate({"where": [{"entity": {"type": "topic", "id": "t1"}}]})

    async def run(found: dict[str, str]) -> recall.RecallCheck:
        names: dict[str, str] = {}

        async def add_names() -> None:
            names.update(found)

        task = recall.start_search(query, names, search, add_names=add_names)
        return await recall.finish_recall(_Graph([]), CONTEXT, _result(query, set()), task)

    assert (await run({"t1": "Harbor Plan"})).ran and seen == ["Harbor Plan"]
    assert (await run({})).skipped == "no_terms" and seen == ["Harbor Plan"]


async def test_the_search_runs_beside_the_engine_with_the_query_terms_and_window() -> None:
    seen: list[tuple[str, Any]] = []

    async def search(text: str, time_range: Any) -> list[str]:  # noqa: ANN401
        seen.append((text, time_range))
        return ["r1"]

    query = RecordQuery.model_validate({"where": [{"field": "status", "in": ["OPEN"]},
                                                  {"field": "updated", "from": "2026-03-01"}]})
    task = recall.start_search(query, {}, search)
    assert await task == ["r1"]
    assert seen == [("open", {"source_updated_after_ms": 1_772_323_200_000})]


class _CarrierGraph(_Graph):
    def __init__(self, rows: list[dict[str, Any]], carriers: dict[str, frozenset[str] | None]) -> None:
        super().__init__(rows)
        self.carriers = carriers
        self.backfilled: list[str] = []

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        return {a: self.carriers[a] for a in app_ids if a in self.carriers}

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool:
        self.backfilled.append(app_id)
        return True


def _mail(key: str) -> dict[str, Any]:
    return {**_row(key, status=None), "recordType": "MAIL", "connectorName": "GMAIL", "connectorId": "gm"}


@pytest.mark.usefixtures("carrier_worker")
class TestARoleTheRecordTypeNeverCarries:
    """A hit of a type whose connector never gives that type the role cannot
    have lost the edge, so it is a miss, not a possible match for the judge."""

    def _query(self, **person: str) -> RecordQuery:
        return _query([{"person": {"role": "assignee", "name": "Ravi", **person}}])

    async def _possible(self, readable: set[str], query: RecordQuery, carriers: frozenset[str] | None) -> list[str]:
        """Of a mail, a ticket nobody is assigned to and one somebody else is, those a hit of search stays possible for."""
        rows = [_row("nobody"), _row("other", assignee="ann"), _mail("mail")]
        readable.update({"nobody", "other", "mail"})
        result = _result(query, set())
        result.connector_ids = ["zd", "gm"]
        graph = _CarrierGraph(rows, {"zd": carriers, "gm": frozenset({"MAIL:AUTHORED_BY"})})
        check = await recall.reconcile(graph, CONTEXT, result, ["nobody", "other", "mail"])
        return sorted(r["_key"] for r in check.possible)

    async def test_a_mail_and_a_ticket_nobody_is_assigned_to_are_misses(self, readable: set[str]) -> None:
        # Somebody else stays possible: several people may be assigned.
        assert await self._possible(readable, self._query(), frozenset({"TICKET:ASSIGNED_TO"})) == ["other"]

    @pytest.mark.parametrize("kind", ["TICKET", "PULL_REQUEST"])
    async def test_only_a_record_whose_own_node_names_nobody_is_dropped(self, readable: set[str], kind: str) -> None:
        """An assignee the sync could not link (a login without an email) has no edge; a record with no such node says nothing."""
        stated = {"unlinked": True, "nobody": False, "silent": None}
        readable.update(stated)
        rows = [{**_row(key), "recordType": kind, "assigneeStated": said} for key, said in stated.items()]
        result = _result(self._query(), set())
        result.connector_ids = ["zd"]
        graph = _CarrierGraph(rows, {"zd": frozenset({f"{kind}:ASSIGNED_TO"})})
        check = await recall.reconcile(graph, CONTEXT, result, list(stated))
        assert sorted(r["_key"] for r in check.possible) == ["silent", "unlinked"]

    async def test_nobody_is_a_fact_only_where_the_connector_is_known_to_write_the_role(self, readable: set[str]) -> None:
        assert await self._possible(readable, self._query(), None) == ["nobody", "other"]

    @pytest.mark.parametrize("role", ["reviewer", "mentioned"])
    async def test_nobody_in_another_role_or_in_any_stays_possible(self, readable: set[str], role: str) -> None:
        """A text may name a reviewer the source holds no field for, and a mention is what search looks for."""
        pairs = frozenset({"TICKET:ASSIGNED_TO", "TICKET:REVIEWED_BY", "TICKET:MENTIONED_IN"})
        assert await self._possible(readable, self._query(role=role), pairs) == ["nobody", "other"]
        anyone = _query([{"person": {"name": "Ravi"}}])
        assert "nobody" in await self._possible(readable, anyone, pairs)

    async def test_until_a_connector_is_backfilled_its_hits_stay_possible_and_the_backfill_starts(
        self, readable: set[str],
    ) -> None:
        rows = [_mail("mail")]
        readable.add("mail")
        graph = _CarrierGraph(rows, {"gm": None})
        result = _result(self._query(), set())
        result.connector_ids = ["gm"]
        check = await recall.reconcile(graph, CONTEXT, result, ["mail"])
        await asyncio.sleep(0)
        assert [r["_key"] for r in check.possible] == ["mail"]
        assert graph.backfilled == ["gm"]

    async def test_a_failed_carrier_read_decides_nothing(self, readable: set[str]) -> None:
        class _Down(_CarrierGraph):
            async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict:
                raise RuntimeError("down")

        readable.add("mail")
        graph = _Down([_mail("mail")], {})
        result = _result(self._query(), set())
        result.connector_ids = ["gm"]
        check = await recall.reconcile(graph, CONTEXT, result, ["mail"])
        assert [r["_key"] for r in check.possible] == ["mail"]

    async def test_a_query_without_people_reads_no_carriers(self, readable: set[str]) -> None:
        class _Counting(_CarrierGraph):
            reads = 0

            async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict:
                type(self).reads += 1
                return {}

        readable.add("t")
        graph = _Counting([_row("t", status=None)], {})
        await recall.reconcile(graph, CONTEXT, _result(_query([{"field": "status", "in": ["OPEN"]}]), set()), ["t"])
        assert _Counting.reads == 0


@pytest.fixture
def carrier_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.retrieval.record_query import role_carriers

    monkeypatch.setattr(role_carriers, "_backfills", role_carriers._Backfills())  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(role_carriers, "PAGE_PAUSE_SECONDS", 0.0)


async def _worker_done() -> None:
    from app.modules.retrieval.record_query import role_carriers

    worker = role_carriers._backfills.worker  # pyright: ignore[reportPrivateUsage]
    if worker is not None:
        await asyncio.wait_for(worker, 2)


class _PagedGraph:
    """A store whose backfill takes ``pages[app]`` pages, recording what each page ran under."""

    def __init__(self, pages: dict[str, int], *, fail: set[str] = frozenset()) -> None:
        self.pages = dict(pages)
        self.fail = set(fail)
        self.calls: list[tuple[str, float | None, str | None]] = []

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        return {a: None if self.pages.get(a, 0) else frozenset() for a in app_ids}

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool:
        from app.core.org_context import bound_org_id
        from app.utils.request_deadline import seconds_left

        self.calls.append((app_id, seconds_left(), bound_org_id()))
        if app_id in self.fail:
            raise TimeoutError("store timeout")
        self.pages[app_id] -= 1
        return self.pages[app_id] == 0


@pytest.mark.usefixtures("carrier_worker")
class TestTheRoleCarrierBackfill:
    """Background work: never under the query's deadline, a bounded page at a time, every queued connector in turn."""

    async def test_it_runs_outside_the_deadline_of_the_query_that_queued_it(self) -> None:
        from app.modules.retrieval.record_query.role_carriers import known_role_carriers
        from app.utils.request_deadline import deadline_after

        graph = _PagedGraph({"big": 3})
        with deadline_after(5.0):
            assert await known_role_carriers(graph, "org", ["big"]) == {}
        await _worker_done()
        assert [c[0] for c in graph.calls] == ["big", "big", "big"]
        assert all(left is None for _, left, _ in graph.calls)
        assert all(org == "org" for _, _, org in graph.calls)

    async def test_connectors_take_turns_so_a_small_one_is_not_held_behind_a_large_one(self) -> None:
        from app.modules.retrieval.record_query.role_carriers import known_role_carriers

        graph = _PagedGraph({"large": 3, "small": 1})
        await known_role_carriers(graph, "org", ["large", "small"])
        await _worker_done()
        assert [c[0] for c in graph.calls] == ["large", "small", "large", "large"]

    async def test_a_burst_of_queries_queues_one_backfill(self) -> None:
        from app.modules.retrieval.record_query.role_carriers import known_role_carriers

        graph = _PagedGraph({"gm": 2})
        for _ in range(5):
            await known_role_carriers(graph, "org", ["gm"])
        await _worker_done()
        assert [c[0] for c in graph.calls] == ["gm", "gm"]

    async def test_a_failed_page_is_not_retried_by_every_query_until_its_wait_is_over(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.modules.retrieval.record_query import role_carriers

        graph = _PagedGraph({"gm": 2}, fail={"gm"})
        await role_carriers.known_role_carriers(graph, "org", ["gm"])
        await _worker_done()
        await role_carriers.known_role_carriers(graph, "org", ["gm"])
        await _worker_done()
        assert [c[0] for c in graph.calls] == ["gm"]
        monkeypatch.setattr(role_carriers, "RETRY_AFTER_SECONDS", 0.0)
        role_carriers._backfills.retry_at.clear()  # pyright: ignore[reportPrivateUsage]
        graph.fail.clear()
        await role_carriers.known_role_carriers(graph, "org", ["gm"])
        await _worker_done()
        assert [c[0] for c in graph.calls] == ["gm", "gm", "gm"]

    async def test_a_copy_queued_while_the_failing_page_ran_waits_out_the_retry_delay(self) -> None:
        from app.modules.retrieval.record_query import role_carriers

        class _QueuedDuringPage(_PagedGraph):
            async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool:
                # Another query meets the connector while this page runs.
                await role_carriers.known_role_carriers(self, org_id, [app_id])
                return await super().backfill_role_carriers(org_id, app_id, limit=limit)

        graph = _QueuedDuringPage({"gm": 2}, fail={"gm"})
        await role_carriers.known_role_carriers(graph, "org", ["gm"])
        await _worker_done()
        assert [c[0] for c in graph.calls] == ["gm"]
        assert ("org", "gm") not in role_carriers._backfills.queue  # pyright: ignore[reportPrivateUsage]


def _ticket(key: str, *, priority: str = "HIGH", due: int | None = None, status: str = "OPEN",
            source: str = "ZENDESK") -> dict[str, Any]:
    row = _row(key, status=status, source=source)
    row["ticket"] = {"status": status, "priority": priority, "dueAt": due}
    return row


PAST_DUE_HIGH = [{"field": "state_category", "in": ["open"]}, {"field": "priority", "in": ["HIGH", "HIGHEST"]},
                 {"field": "due", "to": "2026-12-19"}]


async def test_a_synced_ticket_with_no_due_date_is_no_possible_match_for_past_due(readable: set[str]) -> None:
    """A field its connector writes on every ticket (``CORE_FIELD_WRITERS``) that holds no value is "no value": a miss
    for a range, never unknown. Still undecided: a record whose own fields are not written yet (no type node), and a
    ticket of a connector not known to write the field."""
    jira = "JIRA"
    rows = [
        _ticket("past_due", due=1_765_000_000_000, source=jira),
        _ticket("no_due_high", source=jira), _ticket("no_due_highest", priority="HIGHEST", source=jira),
        _ticket("no_due_too", source=jira), _ticket("zendesk_no_due"),
        _row("not_synced", source=jira),
    ]
    rows[-1]["ticket"] = None
    readable.update(r["_key"] for r in rows)
    query = _query([{"field": "priority", "in": ["HIGH", "HIGHEST"]}, {"field": "due", "to": "2026-12-19"}])
    check = await recall.reconcile(_Graph(rows), CONTEXT, _result(query, {"past_due"}, {"v-past_due"}),
                                   [r["_key"] for r in rows])
    assert sorted(r["_key"] for r in check.possible) == ["not_synced", "zendesk_no_due"]
    assert check.dropped == 3


@pytest.mark.parametrize(("missing", "possible"), [(True, ["unreadable_parent", "top"]), (False, ["readable_parent"])])
async def test_a_parent_condition_reads_only_a_parent_the_user_can_open(
    readable: set[str], missing: bool, possible: list[str],
) -> None:
    rows = [{**_row("readable_parent"), "parentIds": ["epic"]}, {**_row("unreadable_parent"), "parentIds": ["hidden"]},
            {**_row("top"), "parentIds": []}]
    readable.update({"epic", *(r["_key"] for r in rows)})
    query = _query([{"field": "parent", "missing": missing}])
    check = await recall.reconcile(_Graph(rows), CONTEXT, _result(query, set()), [r["_key"] for r in rows])
    assert sorted(r["_key"] for r in check.possible) == sorted(possible)
    # A parent the access check refused never reaches the answer.
    assert not any("hidden" in str(r.get("parent")) or "parentIds" in r for r in check.possible)
