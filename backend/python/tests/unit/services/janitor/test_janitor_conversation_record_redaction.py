"""``conversationRecordRedaction`` redacts, through Node, the cited records the graph no longer holds, and nothing else."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.services import paid_results_cleanup
from app.connectors.services.conversation_redaction_intents import (
    DIRECTORY,
    record_redaction_intent,
    settle_after_delete,
)
from app.connectors.sources.localKB.api.knowledge_hub_models import NodeType
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.indexing.conversation_redaction import (
    CONTAINER_COLLECTIONS,
    REDACT_PATH,
)
from app.scripts.conversation_record_redaction import sweep
from app.services.janitor.tasks.conversation_record_redaction import (
    CITED_PATH,
    READ_PATH,
    REDACTED_PATH,
    UNFINISHED_PATH,
    WITHDRAW_PATH,
    ConversationRecordRedactionTask,
    SweepFailedError,
)
from app.services.paid_cache.cache import PaidResultCache
from app.services.paid_cache.keys import CacheKey
from app.services.paid_cache.locks import InProcessLocks
from tests.support.config_double import bridge_cas
from tests.support.paid_cache import MemoryResultStore, record_in_flight
from tests.unit.services.janitor.support import NOW, FakeGraph, make_ctx

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.janitor.task import BatchResult

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
APPS = CollectionNames.APPS.value


class Graph(FakeGraph):
    async def get_existing_keys(self, collection: str, keys: list[str], transaction: str | None = None) -> set[str]:
        self._check("get_existing_keys")
        return {k for k in keys if self.has(collection, k)}


class Node:
    """Node's routes over a store of citations, answers and the agent journal: each org's cited record ids, the record
    ids its answers read, its journal's record index (`cited` with `source: journal`) and the records of its journal
    streams begun before that index (indexed, then listed by the index, on the first `journalIndex` page); the records
    a redaction was already asked for, and those whose redaction is unfinished (`unfinished`, finished by a redaction);
    and the redaction of some of them."""

    def __init__(
        self,
        cited: dict[str, list[str]],
        *,
        fail: str | None = None,
        read: dict[str, list[str]] | None = None,
        journal: dict[str, list[str]] | None = None,
        older: dict[str, list[str]] | None = None,
        redacted_before: set[str] | None = None,
        unfinished: dict[str, list[str]] | None = None,
    ) -> None:
        self.cited = {org: sorted(set(ids)) for org, ids in cited.items()}
        # Records a redaction was already asked for, cited or only read (Node keeps them per org).
        self.redacted_before = set(redacted_before or ())
        self.read = {org: list(dict.fromkeys(ids)) for org, ids in (read or {}).items()}
        self.journal = {org: sorted(set(ids)) for org, ids in (journal or {}).items()}
        self.older = {org: sorted(set(ids)) for org, ids in (older or {}).items()}
        self.unfinished = {org: sorted(set(ids)) for org, ids in (unfinished or {}).items()}
        self.fail = fail
        self.calls: list[tuple[str, str, dict]] = []
        self.redacted: list[tuple[str, list[str]]] = []
        # The request that reached each of those records last (`request-<id>` unless a test makes a later one).
        self.requests: dict[str, str | None] = {}
        self.withdrawn: list[str] = []
        self.on_redacted: Callable[[], Awaitable[None]] | None = None
        self.on_withdraw: Callable[[], Awaitable[None]] | None = None

    async def post(self, url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        path = url.removeprefix("http://node")
        org = headers["Authorization"].removeprefix("Bearer ")  # the test token below is the org
        self.calls.append((path, org, json))
        if self.fail == path:
            return 503, None
        if path == CITED_PATH:
            source = json.get("source", "citations")
            if source == "journalIndex":
                found = self.older.pop(org, [])
                self.journal[org] = sorted({*self.journal.get(org, []), *found})
                return 200, {"recordIds": found, "next": None}
            store = self.journal if source == "journal" else self.cited
            after, limit = json.get("after"), json["limit"]
            rest = [r for r in store.get(org, []) if after is None or r > after]
            page = rest[:limit]
            return 200, {"recordIds": page, "next": page[-1] if len(rest) > limit else None}
        if path == REDACTED_PATH:
            asked = [r for r in json["recordIds"] if r in self._requested(org)]
            requests = [{"recordId": r, "request": self.requests.get(r, f"request-{r}")} for r in asked]
            if self.on_redacted is not None:
                await self.on_redacted()
            return 200, {
                "redacted": asked,
                "requests": requests,
                "cited": [r for r in json["recordIds"] if r in self.cited.get(org, [])],
            }
        if path == WITHDRAW_PATH:
            if self.on_withdraw is not None:
                await self.on_withdraw()
            for r in json["requests"]:
                if self.requests.get(r["recordId"], f"request-{r['recordId']}") == r["request"]:
                    self.withdrawn.append(r["recordId"])
                    self.redacted_before.discard(r["recordId"])
                    self.unfinished[org] = [u for u in self.unfinished.get(org, []) if u != r["recordId"]]
            return 200, {"withdrawn": len(self.withdrawn)}
        if path == READ_PATH:
            return 200, {"recordIds": list(self.read.get(org, [])), "next": None}
        if path == UNFINISHED_PATH:
            after, limit = json.get("after"), json["limit"]
            unfinished = self.unfinished.get(org, [])
            others = {r for asked_by, ids in self.redacted if asked_by != org for r in ids}
            finished = sorted(self.redacted_before - set(unfinished) - others)
            asked = finished if json.get("finished") else unfinished
            rest = [r for r in asked if after is None or r > after]
            page = rest[:limit]
            return 200, {"recordIds": page, "next": page[-1] if len(rest) > limit else None}
        assert path == REDACT_PATH
        self.redacted.append((org, json["recordIds"]))
        self.redacted_before.update(json["recordIds"])
        self.cited[org] = [r for r in self.cited.get(org, []) if r not in json["recordIds"]]
        self.read[org] = [r for r in self.read.get(org, []) if r not in json["recordIds"]]
        self.journal[org] = [r for r in self.journal.get(org, []) if r not in json["recordIds"]]
        # The route runs every step and marks the records finished at the current version.
        self.unfinished[org] = [r for r in self.unfinished.get(org, []) if r not in json["recordIds"]]
        return 200, {"citations": len(json["recordIds"]), "messages": 0}

    def _requested(self, org: str) -> set[str]:
        return self.redacted_before | set(self.unfinished.get(org, []))


@pytest.fixture(autouse=True)
def _endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))
    # The token is the org it was minted for, so Node above can tell which org asked.
    monkeypatch.setattr("app.services.janitor.node_call.mint_service_token", lambda _secret, claims: claims["orgId"])


@pytest.fixture(autouse=True)
def results(monkeypatch: pytest.MonkeyPatch) -> MemoryResultStore:
    """The deleted records' stored model results."""
    store = MemoryResultStore()
    cache = PaidResultCache(store, InProcessLocks())
    monkeypatch.setattr(paid_results_cleanup.paid_cache_access, "paid_cache_for", lambda *_a, **_k: cache)
    return store


def _config(intents: dict[str, Any] | None = None) -> AsyncMock:
    """The secret Node's token is minted with, and the delete intents the key-value store holds."""
    held = dict(intents or {})
    config = AsyncMock()
    config.get_config.side_effect = lambda key, *a, **k: held.get(key, {"scopedJwtSecret": "secret"})
    config.list_keys_in_directory.side_effect = lambda d: [k for k in held if k.startswith(d)]
    config.delete_config.side_effect = lambda key: held.pop(key, None) is not None
    config.set_config.side_effect = lambda key, value, **_k: held.__setitem__(key, value) or True
    config.held = held
    return bridge_cas(config)


def _graph(*live: str, orgs: list[str] | None = None) -> Graph:
    graph = Graph(orgs or ["org-a"])
    for org in graph.orgs:
        # Each org holds some record no citation names.
        graph.put(RECORDS, f"other-{org}", orgId=org)
    for key in live:
        graph.put(RECORDS, key, orgId="org-a")
    return graph


def _fail_lookups(graph: Graph, collection: str) -> None:
    """Looking ids up in this collection fails; the others still answer."""
    whole = graph.get_existing_keys

    async def failing(asked: str, keys: list[str], transaction: str | None = None) -> set[str]:
        if asked == collection:
            raise RuntimeError(asked)
        return await whole(asked, keys, transaction)

    graph.get_existing_keys = failing  # type: ignore[method-assign]


async def _run(task: ConversationRecordRedactionTask, graph: Graph, cursor: dict | None = None, *, dry_run: bool = False) -> BatchResult:
    return await task.run_batch(make_ctx(graph, cursor=cursor, dry_run=dry_run, config=_config()))


async def _drain(task: ConversationRecordRedactionTask, graph: Graph, *, dry_run: bool = False) -> dict[str, int]:
    return await _drain_with(task, graph, _config(), dry_run=dry_run)


async def _drain_with(
    task: ConversationRecordRedactionTask, graph: Graph, config: AsyncMock, *, dry_run: bool = False, cursor: dict | None = None,
) -> dict[str, int]:
    """Every batch of one run, as the runner chains them; the summed counts."""
    totals = {"processed": 0, "deleted": 0, "skipped": 0, "batches": 0}
    cursor = cursor or {}
    while True:
        result = await task.run_batch(make_ctx(graph, cursor=cursor, dry_run=dry_run, config=config))
        for k in ("processed", "deleted", "skipped"):
            totals[k] += getattr(result, k)
        totals["batches"] += 1
        if not result.more:
            assert result.cursor == {}
            return totals
        cursor = result.cursor or {}


async def test_backfills_records_deleted_before_it_ran_and_keeps_live_ones() -> None:
    graph, node = _graph("live-1", "live-2"), Node({"org-a": ["gone-1", "live-1", "gone-2", "live-2"]})

    totals = await _drain(ConversationRecordRedactionTask(node, redact_unasked=True), graph)

    assert node.redacted == [("org-a", ["gone-1", "gone-2"])]
    assert totals["processed"] == 4 and totals["deleted"] == 2


async def test_cited_records_no_delete_asked_for_are_only_counted_until_somebody_chooses_it() -> None:
    """Their answers would be emptied for good, and every read hides them already."""
    cited = {"org-a": ["asked-gone", "gone-1", "gone-2", "live-1"]}
    for raw, env, removed in (
        ({}, {}, ["asked-gone"]),
        ({"tasks": {"conversationRecordRedaction": {"enabled": True}}}, {}, ["asked-gone"]),
        ({"tasks": {"conversationRecordRedaction": {"dryRun": False}}}, {}, ["asked-gone", "gone-1", "gone-2"]),
        ({}, {"JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN": "false"}, ["asked-gone", "gone-1", "gone-2"]),
    ):
        node = Node(cited, redacted_before={"asked-gone"})
        graph, cursor, skipped = _graph("live-1"), {}, 0
        while True:
            result = await ConversationRecordRedactionTask(node).run_batch(
                make_ctx(graph, cursor=cursor, raw=raw, env=env, config=_config()),
            )
            skipped += result.skipped
            if not result.more:
                break
            cursor = result.cursor or {}
        assert node.redacted == [("org-a", removed)], (raw, env)
        assert skipped == 3 - len(removed)


async def test_the_other_walks_and_a_delete_s_intent_need_no_choice() -> None:
    from app.connectors.services.conversation_redaction_intents import DIRECTORY

    graph = _graph("live-1")
    node = Node(
        {"org-a": ["gone-1"]}, read={"org-a": ["read-gone"]}, journal={"org-a": ["journal-gone"]},
        unfinished={"org-a": ["unfinished-gone"]},
    )
    key = f"{DIRECTORY}org-a/kb1/a1"
    intent = {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["deleted-now"], "requestedAt": 1, "armed": True}

    await _drain_with(ConversationRecordRedactionTask(node), graph, _config({key: intent}))

    assert sorted(r for _org, ids in node.redacted for r in ids) == [
        "deleted-now", "journal-gone", "read-gone", "unfinished-gone",
    ]


async def test_a_cited_record_waits_for_the_choice_in_every_walk_and_a_record_only_read_does_not() -> None:
    """One redaction of a record empties every answer that cites it, whichever walk found the record."""
    found = {"org-a": ["asked-gone", "cited-gone", "only-gone"]}
    walks: tuple[dict[str, Any], ...] = ({"read": found}, {"journal": found}, {"older": found})
    for walk in walks:
        cited = {"org-a": ["asked-gone", "cited-gone"]}
        node = Node(cited, redacted_before={"asked-gone"}, **walk)
        await _drain(ConversationRecordRedactionTask(node), _graph("live-1"))
        assert {r for _org, ids in node.redacted for r in ids} == {"asked-gone", "only-gone"}, walk
        assert node.cited == {"org-a": ["cited-gone"]}

        chosen = Node(cited, **walk)
        await _drain(ConversationRecordRedactionTask(chosen, redact_unasked=True), _graph("live-1"))
        assert chosen.cited == {"org-a": []}


async def test_an_answer_of_node_without_the_cited_records_redacts_nothing() -> None:
    node = Node({"org-a": ["gone-1"]}, read={"org-a": ["gone-1"]})
    whole = node.post

    async def older(url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        status, body = await whole(url, json=json, headers=headers)
        return status, {k: v for k, v in body.items() if k != "cited"} if url.endswith(REDACTED_PATH) else body

    node.post = older  # type: ignore[method-assign]
    with pytest.raises(SweepFailedError):
        await _drain(ConversationRecordRedactionTask(node), _graph("live-1"))
    assert node.redacted == []


async def test_node_failing_to_say_what_was_asked_for_redacts_nothing_and_keeps_the_cursor() -> None:
    node = Node({"org-a": ["gone-1"]}, fail=REDACTED_PATH)
    with pytest.raises(SweepFailedError):
        await _drain(ConversationRecordRedactionTask(node), _graph("live-1"))
    assert node.redacted == []


async def test_a_record_an_answer_read_without_citing_it_is_redacted_too() -> None:
    graph = _graph("live-1")
    node = Node({"org-a": ["live-1"]}, read={"org-a": ["read-gone", "live-1", "live:drive:1"]})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == [("org-a", ["read-gone", "live:drive:1"])] or node.redacted == [("org-a", ["read-gone"])]
    # The requested redactions' own walk first, the unfinished ones and then the finished; then discovery, which asks
    # what it knows of a record before it redacts it.
    assert [p for p, _o, _b in node.calls if p != REDACT_PATH] == [
        UNFINISHED_PATH, UNFINISHED_PATH, CITED_PATH, READ_PATH, REDACTED_PATH, CITED_PATH, CITED_PATH,
    ]


async def test_a_graph_outage_redacts_nothing_and_keeps_the_cursor() -> None:
    graph, node = _graph("live-1"), Node({"org-a": ["gone-1", "live-1"]})
    graph.fail_on.add("get_existing_keys")

    with pytest.raises(RuntimeError, match="get_existing_keys"):
        await _run(ConversationRecordRedactionTask(node), graph, {"org": "org-a", "phase": "citations", "after": "a"})

    assert node.redacted == []


async def test_node_failing_to_list_or_to_redact_keeps_the_cursor() -> None:
    for path in (CITED_PATH, REDACT_PATH):
        node = Node({"org-a": ["gone-1"]}, fail=path)
        with pytest.raises((SweepFailedError, IndexingError)):
            await _run(ConversationRecordRedactionTask(node, redact_unasked=True), _graph(), {"unfinished": True})
        assert node.redacted == []


async def test_an_org_whose_graph_holds_no_record_is_skipped_not_redacted() -> None:
    node = Node({"org-a": ["r1", "r2"]})

    totals = await _drain(ConversationRecordRedactionTask(node), Graph(["org-a"]))

    assert node.redacted == []
    assert totals["skipped"] == 2


async def test_resumes_from_its_cursor_page_by_page_phase_by_phase_and_org_by_org() -> None:
    graph = _graph("live-1", orgs=["org-a", "org-b"])
    node = Node({"org-a": ["gone-1", "gone-2", "live-1"], "org-b": ["gone-b"]})
    task = ConversationRecordRedactionTask(node, page=2, redact_unasked=True)

    # The requested redactions' walk first: per org a page of the unfinished and one of the finished, none of either here.
    walked = await _run(task, graph)
    for org, phase in (("org-a", "finished"), ("org-b", "unfinished"), ("org-b", "finished")):
        assert walked.cursor == {"unfinished": {"org": org, "phase": phase, "after": None}}
        walked = await _run(task, graph, walked.cursor)
    assert walked.cursor == {"unfinished": True}
    first = await _run(task, graph, walked.cursor)
    done = {"unfinished": True}
    assert first.more and first.cursor == {"org": "org-a", "phase": "citations", "after": "gone-2", **done}
    second = await _run(task, graph, first.cursor)
    assert second.cursor == {"org": "org-a", "phase": "readers", "after": None, **done}
    third = await _run(task, graph, second.cursor)
    assert third.cursor == {"org": "org-a", "phase": "journalIndex", "after": None, **done}
    fourth = await _run(task, graph, third.cursor)
    assert fourth.cursor == {"org": "org-a", "phase": "journal", "after": None, **done}
    sixth = await _run(task, graph, fourth.cursor)
    assert sixth.cursor == {"org": "org-b", "phase": "citations", "after": None, **done}
    cursor: dict = sixth.cursor
    while cursor:
        cursor = (await _run(task, graph, cursor)).cursor

    cited = [(org, body.get("source"), body.get("after")) for path, org, body in node.calls if path == CITED_PATH]
    assert cited == [
        ("org-a", None, None), ("org-a", None, "gone-2"), ("org-a", "journalIndex", None), ("org-a", "journal", None),
        ("org-b", None, None), ("org-b", "journalIndex", None), ("org-b", "journal", None),
    ]
    assert node.redacted == [("org-a", ["gone-1", "gone-2"]), ("org-b", ["gone-b"])]


async def test_finds_records_only_the_journal_holds_text_of_older_streams_first() -> None:
    graph = _graph("live-1")
    node = Node({}, journal={"org-a": ["gone-j", "live-1"]}, older={"org-a": ["gone-o", "live-1"]})

    totals = await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == [("org-a", ["gone-o"]), ("org-a", ["gone-j"])]
    assert totals["deleted"] == 2
    # A run that wrote a deleted record's text after its redaction is listed by the index again, and redacted again.
    node.journal["org-a"].append("gone-j")
    assert (await _drain(ConversationRecordRedactionTask(node), graph))["deleted"] == 1


async def test_node_failing_to_index_older_streams_keeps_the_phase() -> None:
    node = Node({}, older={"org-a": ["gone-o"]}, fail=CITED_PATH)
    with pytest.raises(SweepFailedError):
        await _run(ConversationRecordRedactionTask(node), _graph(), {"org": "org-a", "phase": "journalIndex", "after": None})
    assert node.redacted == [] and node.older == {"org-a": ["gone-o"]}


async def test_a_second_pass_finds_nothing_and_catches_a_fork_copy_made_meanwhile() -> None:
    graph, node = _graph("live-1"), Node({"org-a": ["gone-1", "live-1"]})
    task = ConversationRecordRedactionTask(node, redact_unasked=True)
    await _drain(task, graph)

    again = await _drain(task, graph)
    assert again["deleted"] == 0 and node.redacted == [("org-a", ["gone-1"])]

    # A fork copied the citation, text and all, while the redaction ran: Node lists it unredacted again.
    node.cited["org-a"].append("gone-1")
    healed = await _drain(task, graph)
    assert healed["deleted"] == 1 and node.redacted[-1] == ("org-a", ["gone-1"])


async def test_dry_run_counts_and_changes_nothing() -> None:
    node = Node({"org-a": ["gone-1", "live-1"]})
    totals = await _drain(ConversationRecordRedactionTask(node), _graph("live-1"), dry_run=True)
    assert totals["deleted"] == 1 and node.redacted == []


async def test_the_operator_command_runs_every_batch_once_or_one_org() -> None:
    graph = _graph("live-1", orgs=["org-a", "org-b"])
    node = Node({"org-a": ["gone-1", "gone-2", "live-1"], "org-b": ["gone-b"]})
    log = logging.getLogger("test")

    totals = await sweep(ConversationRecordRedactionTask(node, page=1, only_org="org-b", redact_unasked=True), graph, _config(), log)
    assert totals == {"processed": 1, "redacted": 1, "skipped": 0, "failed": 0, "finished": True}
    assert node.redacted == [("org-b", ["gone-b"])]

    totals = await sweep(ConversationRecordRedactionTask(node, page=1, redact_unasked=True), graph, _config(), log)
    assert totals["finished"] and totals["redacted"] == 2
    # The live record its citations name, and the three finished redactions, once each: nothing is redacted again.
    assert await sweep(ConversationRecordRedactionTask(node, redact_unasked=True), graph, _config(), log) == {
        "processed": 4, "redacted": 0, "skipped": 0, "failed": 0, "finished": True,
    }

    graph.fail_on.add("get_existing_keys")
    failed = await sweep(ConversationRecordRedactionTask(node, redact_unasked=True), graph, _config(), log)
    assert failed["failed"] == 1 and not failed["finished"]


async def test_one_org_s_run_never_reaches_another_org_even_when_its_org_is_absent() -> None:
    """A cursor naming an org that is gone falls through to the next org; an explicit --org must not."""
    graph = _graph(orgs=["org-b"])
    node = Node({"org-b": ["gone-b"]})
    other = f"{DIRECTORY}org-b/kb1/x"
    config = _config({other: {"orgId": "org-b", "connectorId": "kb1", "recordIds": ["gone-b"], "requestedAt": 1, "armed": True}})

    totals = await sweep(ConversationRecordRedactionTask(node, only_org="org-a"), graph, config, logging.getLogger("test"))

    assert totals == {"processed": 0, "redacted": 0, "skipped": 0, "failed": 0, "finished": True}
    assert node.calls == [] and other in config.held


async def test_a_delete_intent_is_settled_first_even_when_the_org_holds_no_record_any_more() -> None:
    """Deleting an org's only knowledge base leaves its graph empty: the sweep's guard skips such an org, the intent
    named its records and is settled."""
    key = f"{DIRECTORY}org-a/kb1/x"
    config = _config({key: {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["gone-1", "gone-2"], "requestedAt": 1, "armed": True}})
    node = Node({"org-a": ["gone-1", "gone-2"]})

    result = await ConversationRecordRedactionTask(node).run_batch(make_ctx(Graph(["org-a"]), config=config))

    assert node.redacted[0] == ("org-a", ["gone-1", "gone-2"])
    assert key not in config.held
    assert result.deleted >= 2


async def test_a_delete_intent_whose_redaction_fails_stays_and_the_batch_raises_for_the_runner(results: MemoryResultStore) -> None:
    """Its stored model results go all the same: they do not need Node's redaction route."""
    await _store_result(PaidResultCache(results, InProcessLocks()), "org-a", "gone-1")
    key = f"{DIRECTORY}org-a/kb1/x"
    config = _config({key: {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["gone-1"], "requestedAt": 1, "armed": True}})

    with pytest.raises(IndexingError):
        await ConversationRecordRedactionTask(Node({}, fail=REDACT_PATH)).run_batch(make_ctx(_graph(), config=config))

    assert key in config.held and results.paths("org-a", "gone-1") == []


async def test_an_unarmed_intent_of_a_delete_still_running_is_left_alone() -> None:
    key = f"{DIRECTORY}org-a/kb1/x"
    config = _config({key: {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["r"], "requestedAt": NOW, "armed": False}})
    node = Node({})

    await ConversationRecordRedactionTask(node).run_batch(make_ctx(_graph(), config=config))

    assert key in config.held and node.redacted == []


async def test_an_org_emptied_by_its_last_deletes_has_only_what_a_redaction_removed_cleared_again() -> None:
    """A run still going when an org's last records were deleted can journal their text after; the org's graph is then
    empty. Only a record a redaction already removed is cleared again: another may be missing only because the graph is
    being filled."""
    node = Node({"org-a": ["r1", "r2"]}, redacted_before={"r1"})

    totals = await _drain(ConversationRecordRedactionTask(node), Graph(["org-a"]))

    assert node.redacted == [("org-a", ["r1"])]
    assert totals["skipped"] == 1


async def test_a_record_only_read_by_a_run_still_going_at_the_org_s_last_delete_is_cleared_on_the_next_sweep() -> None:
    """The org's last record is deleted while a run that read it, and cites nothing, is still going: the redaction then
    finds no text. The answer the run writes after it names the record only as read; the next sweep of the emptied org
    clears it, because Node says a redaction was asked for that record."""
    node = Node({}, read={"org-a": ["last", "never-deleted"]}, redacted_before={"last"})

    totals = await _drain(ConversationRecordRedactionTask(node), Graph(["org-a"]))

    assert node.redacted == [("org-a", ["last"])]
    assert totals["deleted"] == 1 and totals["skipped"] == 1


async def test_node_failing_to_say_what_it_redacted_fails_the_batch() -> None:
    node = Node({"org-a": ["r1"]}, fail=REDACTED_PATH, redacted_before={"r1"})

    with pytest.raises(SweepFailedError):
        await _drain(ConversationRecordRedactionTask(node), Graph(["org-a"]))
    assert node.redacted == []


async def test_an_intent_is_settled_in_a_batch_in_the_middle_of_a_sweep() -> None:
    key = f"{DIRECTORY}org-a/kb1/x"
    config = _config({key: {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["gone-1"], "requestedAt": 1, "armed": True}})
    node = Node({"org-a": ["live-1"]})
    cursor = {"org": "org-a", "phase": "citations", "after": "a"}

    await ConversationRecordRedactionTask(node).run_batch(make_ctx(_graph("live-1"), cursor=cursor, config=config))

    assert ("org-a", ["gone-1"]) in node.redacted and key not in config.held


async def test_intents_still_due_never_hold_the_sweep_back_and_a_later_intent_is_reached() -> None:
    """A full page of intents whose delete is still running (connector DELETING, records still in the graph) stays
    due: each batch must still sweep a page and move on to the intents after them."""
    from app.connectors.services.conversation_redaction_intents import DIRECTORY
    from app.services.janitor.tasks.conversation_record_redaction import (
        INTENTS_PER_BATCH,
    )

    graph = _graph(*(f"held-{i}" for i in range(INTENTS_PER_BATCH)), "live-1", "live-2")
    graph.put(CollectionNames.APPS.value, "kb1", orgId="org-a", status="DELETING")
    intents = {
        f"{DIRECTORY}org-a/kb1/{i:03d}": {"orgId": "org-a", "connectorId": "kb1", "recordIds": [f"held-{i}"], "requestedAt": 1, "armed": True}
        for i in range(INTENTS_PER_BATCH)
    }
    later = f"{DIRECTORY}org-a/kb1/zzz"
    intents[later] = {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["gone-1"], "requestedAt": 1, "armed": True}
    config = _config(intents)
    node = Node({"org-a": ["a-gone", "live-1", "live-2", "z-gone"]})
    task = ConversationRecordRedactionTask(node, page=2, redact_unasked=True)

    first = await task.run_batch(make_ctx(graph, cursor={"org": "org-a", "phase": "citations", "after": None}, config=config))
    assert first.more and first.cursor["intents"] == f"{DIRECTORY}org-a/kb1/{INTENTS_PER_BATCH - 1:03d}"
    assert first.cursor["after"] == "live-1" and node.redacted == [("org-a", ["a-gone"])]

    second = await task.run_batch(make_ctx(graph, cursor=first.cursor, config=config))
    assert ("org-a", ["gone-1"]) in node.redacted and later not in config.held
    assert ("org-a", ["z-gone"]) in node.redacted
    # Every intent still due stays for its delete; the sweep's run goes on from the start of the intents.
    assert all(k in config.held for k in intents if k != later)
    assert "intents" not in second.cursor


async def test_a_sweep_that_ended_is_not_run_again_while_the_intents_go_on() -> None:
    from app.connectors.services.conversation_redaction_intents import DIRECTORY
    from app.services.janitor.tasks.conversation_record_redaction import (
        _PHASES,
        INTENTS_PER_BATCH,
    )

    graph = _graph(*(f"held-{i}" for i in range(INTENTS_PER_BATCH + 1)))
    graph.put(CollectionNames.APPS.value, "kb1", orgId="org-a", status="DELETING")
    config = _config({
        f"{DIRECTORY}org-a/kb1/{i:03d}": {"orgId": "org-a", "connectorId": "kb1", "recordIds": [f"held-{i}"], "requestedAt": 1, "armed": True}
        for i in range(INTENTS_PER_BATCH + 1)
    })
    node = Node({})
    task = ConversationRecordRedactionTask(node)

    # The sweep's last page: it ends in this batch while a full page of intents is still due.
    first = await task.run_batch(make_ctx(graph, cursor={"org": "org-a", "phase": _PHASES[-1], "after": None}, config=config))
    assert first.more and first.cursor == {"swept": True, "intents": f"{DIRECTORY}org-a/kb1/{INTENTS_PER_BATCH - 1:03d}"}
    sweeps = sum(1 for path, _o, _j in node.calls if path in (CITED_PATH, READ_PATH))

    second = await task.run_batch(make_ctx(graph, cursor=first.cursor, config=config))
    assert not second.more and second.cursor == {}
    assert sum(1 for path, _o, _j in node.calls if path in (CITED_PATH, READ_PATH)) == sweeps


async def test_intents_count_only_what_they_redact_and_a_dry_run_counts_them_once() -> None:
    key = f"{DIRECTORY}org-a/kb1/x"
    entry = {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["gone-1", "live-1"], "requestedAt": 1, "armed": True}
    graph = _graph("live-1")
    graph.put(CollectionNames.APPS.value, "kb1", orgId="org-a", status="DELETING")

    dry = await _drain_with(ConversationRecordRedactionTask(Node({})), graph, _config({key: dict(entry)}), dry_run=True)
    assert dry["deleted"] == 1

    config = _config({key: dict(entry)})
    live = await _drain_with(ConversationRecordRedactionTask(Node({})), graph, config)
    assert live["deleted"] == 1
    assert config.held[key]["recordIds"] == ["live-1"]


async def test_a_dry_run_counts_every_due_intent_once_past_a_full_page() -> None:
    from app.connectors.services.conversation_redaction_intents import DIRECTORY
    from app.services.janitor.tasks.conversation_record_redaction import (
        INTENTS_PER_BATCH,
    )

    intents = {
        f"{DIRECTORY}org-a/kb1/{i:03d}": {"orgId": "org-a", "connectorId": "kb1", "recordIds": [f"gone-{i}"], "requestedAt": 1, "armed": True}
        for i in range(INTENTS_PER_BATCH + 1)
    }
    config = _config(intents)

    dry = await _drain_with(ConversationRecordRedactionTask(Node({})), _graph(), config, dry_run=True)

    assert dry["deleted"] == INTENTS_PER_BATCH + 1
    assert config.held == intents


async def test_a_record_whose_redaction_is_unfinished_or_older_is_redacted_again_whatever_the_graph_holds() -> None:
    """A record an older release redacted (its citations already marked, so no other phase lists it), or whose last
    redaction failed part way: the sweep runs it again through the redact route, which finishes it at the current
    version, even when the graph holds the id again (its delete was confirmed)."""
    graph = _graph("again")
    node = Node({}, unfinished={"org-a": ["old-1", "again"]})

    totals = await _drain(ConversationRecordRedactionTask(node), graph)

    assert sorted(r for _org, ids in node.redacted for r in ids) == ["again", "old-1"]
    assert totals["deleted"] == 2 and node.unfinished["org-a"] == []
    # Finished: a second run asks again and redacts nothing.
    node.redacted.clear()
    await _drain(ConversationRecordRedactionTask(node), graph)
    assert node.redacted == []


async def test_a_discovery_page_that_keeps_failing_never_holds_back_an_unfinished_redaction() -> None:
    """A record lookup failing in the citations phase raises on every attempt; the unfinished redactions have a walk
    of their own, done first, so they are finished all the same."""
    graph = _graph("live-1")
    _fail_lookups(graph, RECORDS)
    node = Node({"org-a": ["gone-1"]}, unfinished={"org-a": ["requested"]})
    task = ConversationRecordRedactionTask(node)

    cursor: dict = {}
    with pytest.raises(RuntimeError, match=RECORDS):
        for _ in range(5):
            cursor = (await _run(task, graph, cursor)).cursor or {}

    assert node.redacted == [("org-a", ["requested"])]
    assert cursor == {"unfinished": True}


def _intent(org: str, *ids: str, **fields: object) -> dict[str, Any]:
    return {"orgId": org, "connectorId": "kb1", "recordIds": list(ids), "requestedAt": 1, "armed": True, **fields}


async def _store_result(cache: PaidResultCache, org: str, record: str, page: str = "p1") -> None:
    with record_in_flight(org, record):
        await cache.get_or_compute(CacheKey(org, record, "ocr_page", 1, "m", "p", "q", page), AsyncMock(return_value="text"))


async def test_an_intent_keeps_the_ids_not_purged_and_never_holds_back_another_org(
    monkeypatch: pytest.MonkeyPatch, results: MemoryResultStore,
) -> None:
    cache = PaidResultCache(results, InProcessLocks())
    for org, record in (("org-a", "gone-1"), ("org-a", "gone-2"), ("org-b", "gone-3"), ("org-a", "live-1")):
        await _store_result(cache, org, record)
    monkeypatch.setenv("PAID_CACHE_WRITE", "off")      # results stored before it was switched off go too
    first, second = f"{DIRECTORY}org-a/kb1/x", f"{DIRECTORY}org-b/kb1/x"
    config = _config({first: _intent("org-a", "gone-1", "gone-2", "live-1"), second: _intent("org-b", "gone-3")})
    graph, node = _graph("live-1", orgs=["org-a", "org-b"]), Node({"org-a": ["gone-1", "gone-2"], "org-b": ["gone-3"]})
    purge = results.purge_records
    refused = {"gone-2"}

    async def partly(org: str, ids: list[str]) -> dict[str, BaseException | None]:
        done = await purge(org, [i for i in ids if i not in refused])
        return {**done, **{i: OSError("storage") for i in ids if i in refused}}

    results.purge_records = partly  # type: ignore[method-assign]
    await _drain_with(ConversationRecordRedactionTask(node), graph, config)

    assert next(ids for org, ids in node.redacted if org == "org-a") == ["gone-1", "gone-2"]
    assert config.held[first]["recordIds"] == ["gone-2"] and second not in config.held
    assert results.paths("org-a", "gone-1") == [] == results.paths("org-b", "gone-3") and results.paths("org-a", "gone-2")

    refused.clear()
    await _drain_with(ConversationRecordRedactionTask(node), graph, config)
    assert first not in config.held and results.paths("org-a", "gone-2") == []
    assert results.paths("org-a", "live-1")      # held by the graph: never purged


async def test_what_a_parse_stored_after_a_delete_during_a_redis_outage_goes_at_the_next_run(
    monkeypatch: pytest.MonkeyPatch, results: MemoryResultStore,
) -> None:
    class Down(InProcessLocks):
        degraded = True

    monkeypatch.setenv("PAID_CACHE_WRITE", "on")
    parsing = PaidResultCache(results, InProcessLocks())
    await _store_result(parsing, "org-a", "gone-1")
    healthy = paid_results_cleanup.paid_cache_access.paid_cache_for
    config, node, graph = _config(), Node({}), _graph()
    keys = await record_redaction_intent(config, org_id="org-a", connector_id="kb1", record_ids=["gone-1"])

    monkeypatch.setattr(paid_results_cleanup.paid_cache_access, "paid_cache_for", lambda *_a, **_k: PaidResultCache(results, Down()))
    monkeypatch.setattr("app.connectors.services.conversation_redaction_intents.redact_record_text", AsyncMock())
    await settle_after_delete(config, graph, logging.getLogger("test"), keys)
    assert results.paths("org-a", "gone-1") == [] and config.held[keys[0]]["armed"] is True
    await _store_result(parsing, "org-a", "gone-1", "late")
    assert results.paths("org-a", "gone-1")

    monkeypatch.setattr(paid_results_cleanup.paid_cache_access, "paid_cache_for", healthy)
    await _drain_with(ConversationRecordRedactionTask(node), graph, config)
    assert results.paths("org-a", "gone-1") == [] and keys[0] not in config.held


async def test_a_confirmed_intent_purges_only_what_the_graph_does_not_hold(results: MemoryResultStore) -> None:
    """A record delete its consumer gave up on: nothing else removes its results, but its id may name a live record again."""
    cache = PaidResultCache(results, InProcessLocks())
    for org, record in (("org-a", "again"), ("org-a", "gone-1"), ("org-b", "gone-1")):
        await _store_result(cache, org, record)
    keys = {r: f"{DIRECTORY}org-a/record/{r}" for r in ("again", "gone-1")}
    config = _config({key: _intent("org-a", r, confirmed=True) for r, key in keys.items()})
    node = Node({})

    for _ in range(2):      # a second run finds nothing left to do
        await _drain_with(ConversationRecordRedactionTask(node), _graph("again"), config)
        assert not set(keys.values()) & set(config.held)
        assert results.paths("org-a", "gone-1") == [] and results.paths("org-a", "again")
        assert results.paths("org-b", "gone-1")
    assert sorted(r for _org, ids in node.redacted for r in ids) == ["again", "gone-1"]


async def test_a_confirmed_intent_purges_nothing_while_the_graph_or_the_storage_fails(results: MemoryResultStore) -> None:
    await _store_result(PaidResultCache(results, InProcessLocks()), "org-a", "gone-1")
    key = f"{DIRECTORY}org-a/record/x"
    config = _config({key: _intent("org-a", "gone-1", confirmed=True)})
    task = ConversationRecordRedactionTask(Node({}))

    down = _graph()
    _fail_lookups(down, RECORDS)
    with pytest.raises(RuntimeError, match=RECORDS):
        await _drain_with(task, down, config)
    assert key in config.held and results.paths("org-a", "gone-1")

    purge = results.purge_records
    results.purge_records = AsyncMock(side_effect=OSError("storage"))  # type: ignore[method-assign]
    await _drain_with(task, _graph(), config)
    assert config.held[key]["recordIds"] == ["gone-1"] and results.paths("org-a", "gone-1")

    results.purge_records = purge  # type: ignore[method-assign]
    await _drain_with(task, _graph(), config)
    assert key not in config.held and results.paths("org-a", "gone-1") == []


async def test_a_dry_run_purges_nothing(results: MemoryResultStore) -> None:
    await _store_result(PaidResultCache(results, InProcessLocks()), "org-a", "gone-1")
    plain = f"{DIRECTORY}org-a/kb1/x"

    config = _config({plain: _intent("org-a", "gone-1")})
    await _drain_with(ConversationRecordRedactionTask(Node({})), _graph(), config, dry_run=True)
    assert plain in config.held and results.paths("org-a", "gone-1")


async def test_a_slow_purge_ends_the_page_and_the_next_batch_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.tasks.conversation_record_redaction.PURGE_SECONDS", 0.0)
    config = _config({f"{DIRECTORY}org-a/kb1/{i}": _intent("org-a", f"gone-{i}") for i in range(3)})
    node = Node({})
    task = ConversationRecordRedactionTask(node)

    first = await task.run_batch(make_ctx(_graph(), config=config))
    assert len(node.redacted) == 1 and first.more and first.cursor["intents"] == f"{DIRECTORY}org-a/kb1/0"

    await _drain_with(task, _graph(), config, cursor=first.cursor)
    assert not [k for k in config.held if k.startswith(DIRECTORY)]


# --- containers: an answer also lists the record groups and apps its tools named -----------------------------------


@pytest.mark.parametrize("kind", [GROUPS, APPS])
@pytest.mark.parametrize("walk", ["read", "journal", "older"])
async def test_a_container_that_exists_is_not_a_deleted_record(kind: str, walk: str) -> None:
    graph = _graph("live-1")
    graph.put(kind, "container-1", orgId="org-a")
    node = Node({"org-a": []}, **{walk: {"org-a": ["container-1", "live-1"]}})

    totals = await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == []
    assert totals["deleted"] == 0 and totals["skipped"] == 0


@pytest.mark.parametrize("walk", ["read", "journal", "older"])
async def test_a_deleted_record_beside_a_container_that_exists_still_goes(walk: str) -> None:
    graph = _graph("live-1")
    graph.put(GROUPS, "group-1", orgId="org-a")
    graph.put(APPS, "app-1", orgId="org-a")
    node = Node({"org-a": []}, **{walk: {"org-a": ["app-1", "gone-1", "group-1", "live-1"]}})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == [("org-a", ["gone-1"])]


def test_every_kind_of_node_a_listing_can_name_is_asked_about() -> None:
    """A kind the hub gains is named in answers from that day: the sweep must know where to look it up."""
    looked_up = {
        NodeType.RECORD: RECORDS, NodeType.FOLDER: RECORDS, NodeType.RECORD_GROUP: GROUPS, NodeType.APP: APPS,
    }
    assert set(looked_up) == set(NodeType)
    assert set(looked_up.values()) == {RECORDS, *CONTAINER_COLLECTIONS}


async def test_a_container_really_deleted_goes_as_a_deleted_record_does() -> None:
    """Nothing in the graph tells its id from a deleted record's."""
    graph, node = _graph("live-1"), Node({"org-a": []}, read={"org-a": ["group-gone", "live-1"]})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == [("org-a", ["group-gone"])]


@pytest.mark.parametrize("kind", [GROUPS, APPS])
@pytest.mark.parametrize("walk", ["read", "unfinished"])
async def test_a_container_that_cannot_be_looked_up_redacts_nothing_and_keeps_the_cursor(kind: str, walk: str) -> None:
    graph = _graph("live-1")
    _fail_lookups(graph, kind)
    node = Node({"org-a": []}, **{walk: {"org-a": ["gone-1", "live-1"]}})

    with pytest.raises(RuntimeError, match=kind):
        await _drain(ConversationRecordRedactionTask(node), graph)
    assert node.redacted == []


async def test_a_graph_with_containers_and_no_record_is_still_one_not_filled_yet() -> None:
    graph = Graph(["org-a"])
    graph.put(APPS, "app-1", orgId="org-a")
    node = Node({"org-a": []}, read={"org-a": ["app-1", "r1", "r2"]}, redacted_before={"r2"})

    totals = await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == [("org-a", ["r2"])]
    # The app is held, not skipped.
    assert totals["skipped"] == 1


@pytest.mark.parametrize("kind", [GROUPS, APPS])
async def test_a_redaction_asked_for_a_container_that_exists_is_not_run_again(kind: str) -> None:
    graph = _graph("live-1")
    graph.put(kind, "container-1", orgId="org-a")
    node = Node({"org-a": []}, unfinished={"org-a": ["container-1", "gone-1"]})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.redacted == [("org-a", ["gone-1"])]


@pytest.mark.parametrize("kind", [GROUPS, APPS])
@pytest.mark.parametrize("walk", ["read", "journal", "older", "unfinished"])
async def test_a_redaction_asked_for_a_container_that_exists_is_taken_back(kind: str, walk: str) -> None:
    """Left recorded, finished or not, Node would redact again every answer that names it when its chat is used or copied."""
    graph = _graph("live-1")
    graph.put(kind, "container-1", orgId="org-a")
    node = Node({"org-a": []}, redacted_before={"container-1", "gone-1"}, **{walk: {"org-a": ["container-1", "gone-1"]}})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.withdrawn == ["container-1"]
    assert node.redacted == [("org-a", ["gone-1"])]


@pytest.mark.parametrize("kind", [GROUPS, APPS])
async def test_a_finished_redaction_of_a_container_that_no_text_names_any_more_is_taken_back(kind: str) -> None:
    """The redaction emptied every answer that named the container, so no walk over the texts finds its id again. Left
    recorded, Node would empty each new answer that names it when its chat is used or copied."""
    graph = _graph("live-1")
    graph.put(kind, "container-1", orgId="org-a")
    node = Node({"org-a": []}, redacted_before={"container-1", "gone-1", "live-1"})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert node.withdrawn == ["container-1"]
    # A record's finished redaction stays as it is, and is not run again: neither the deleted one's nor the one of a
    # record that came back since.
    assert node.redacted == [] and node.redacted_before == {"gone-1", "live-1"}


async def test_the_finished_redactions_are_walked_page_by_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.janitor.tasks.conversation_record_redaction.UNFINISHED_PAGE", 2)
    graph = _graph("live-1")
    graph.put(GROUPS, "e-group", orgId="org-a")
    node = Node({"org-a": []}, redacted_before={"a", "b", "c", "d", "e-group"})

    await _drain(ConversationRecordRedactionTask(node), graph)

    finished = [body.get("after") for path, _org, body in node.calls if path == UNFINISHED_PATH and body.get("finished")]
    assert finished == [None, "b", "d"]
    assert node.withdrawn == ["e-group"]


async def test_a_dry_run_takes_no_redaction_back() -> None:
    graph = _graph("live-1")
    graph.put(GROUPS, "group-1", orgId="org-a")
    node = Node({"org-a": []}, unfinished={"org-a": ["group-1"]})

    await _run(ConversationRecordRedactionTask(node), graph, dry_run=True)

    assert [path for path, _org, _body in node.calls] == [UNFINISHED_PATH]


async def test_the_redaction_of_a_container_deleted_meanwhile_is_not_taken_back() -> None:
    graph = _graph("live-1")
    graph.put(GROUPS, "group-1", orgId="org-a")
    node = Node({"org-a": []}, unfinished={"org-a": ["group-1"]})

    async def deleted() -> None:
        graph.docs[GROUPS].pop("group-1", None)

    node.on_redacted = deleted
    await _run(ConversationRecordRedactionTask(node), graph)

    assert node.withdrawn == [] and node.unfinished["org-a"] == ["group-1"]


async def test_a_container_deleted_as_its_redaction_is_taken_back_is_asked_for_again() -> None:
    graph = _graph("live-1")
    graph.put(GROUPS, "group-1", orgId="org-a")
    graph.put(GROUPS, "group-2", orgId="org-a")
    node = Node({"org-a": []}, unfinished={"org-a": ["group-1", "group-2"]})

    async def deleted() -> None:
        graph.docs[GROUPS].pop("group-1", None)

    node.on_withdraw = deleted
    result = await _run(ConversationRecordRedactionTask(node), graph)

    assert result.deleted == 1

    assert sorted(node.withdrawn) == ["group-1", "group-2"]
    assert node.redacted == [("org-a", ["group-1"])]


@pytest.mark.parametrize("listing", [True, False])
async def test_finished_redactions_that_cannot_be_taken_back_hold_nothing_else_back(listing: bool) -> None:
    graph = _graph("live-1", orgs=["org-a", "org-b"])
    graph.put(GROUPS, "group-1", orgId="org-a")
    node = Node({"org-b": ["gone-1"]}, redacted_before={"group-1", "gone-1"}, unfinished={"org-b": ["late"]})
    post = node.post

    async def refusing(url: str, *, json: dict, headers: dict) -> tuple[int, Any]:
        path = url.removeprefix("http://node")
        if (path == UNFINISHED_PATH and json.get("finished")) if listing else path == WITHDRAW_PATH:
            return 503, None
        return await post(url, json=json, headers=headers)

    node.post = refusing
    task, cursor, failed = ConversationRecordRedactionTask(node), None, 0
    for _ in range(30):
        result = await _run(task, graph, cursor)
        cursor, failed = result.cursor, failed + result.failed
        if not result.more:
            break
    assert not result.more and failed >= 1 and node.withdrawn == []
    # The next org's unfinished redaction, and the walks after this one.
    assert ("org-b", ["late"]) in node.redacted and ("org-b", ["gone-1"]) in node.redacted


async def test_a_redaction_that_cannot_be_taken_back_keeps_the_cursor() -> None:
    graph = _graph("live-1")
    graph.put(GROUPS, "group-1", orgId="org-a")
    node = Node({"org-a": []}, unfinished={"org-a": ["group-1", "zone-gone"]}, fail=WITHDRAW_PATH)

    with pytest.raises(SweepFailedError):
        await _drain(ConversationRecordRedactionTask(node), graph)
    assert node.redacted == []


async def test_an_unfinished_redaction_of_a_record_the_graph_holds_is_still_run_again() -> None:
    graph = _graph("live-1")
    node = Node({"org-a": []}, unfinished={"org-a": ["live-1", "gone-1"]})

    await _drain(ConversationRecordRedactionTask(node), graph)

    assert sorted(r for _org, ids in node.redacted for r in ids) == ["gone-1", "live-1"]


async def test_a_delete_s_own_records_never_wait_for_what_the_containers_say() -> None:
    """An intent names records only: its ids are asked of the records alone, so one that a container shares, and an
    outage of the containers, hold nothing back."""
    graph = _graph("live-1")
    graph.put(GROUPS, "deleted-1", orgId="org-a")
    whole = graph.get_existing_keys
    asked: list[str] = []

    async def noted(collection: str, keys: list[str], transaction: str | None = None) -> set[str]:
        asked.append(collection)
        return await whole(collection, keys, transaction)

    graph.get_existing_keys = noted  # type: ignore[method-assign]
    key = f"{DIRECTORY}org-a/kb1/a1"
    intent = {"orgId": "org-a", "connectorId": "kb1", "recordIds": ["deleted-1"], "requestedAt": 1, "armed": True}
    node = Node({"org-a": []})

    # The batch that settles the intent; the sweep's walk over the requested redactions starts after it.
    await ConversationRecordRedactionTask(node).run_batch(make_ctx(graph, config=_config({key: intent})))

    assert node.redacted == [("org-a", ["deleted-1"])]
    assert set(asked) == {RECORDS}


async def test_the_operator_command_keeps_the_answers_that_list_a_container() -> None:
    graph = _graph("live-1")
    graph.put(GROUPS, "group-1", orgId="org-a")
    node = Node({"org-a": []}, read={"org-a": ["group-1", "gone-1"]})

    totals = await sweep(
        ConversationRecordRedactionTask(node, redact_unasked=True), graph, _config(), logging.getLogger("test"),
    )

    assert node.redacted == [("org-a", ["gone-1"])]
    assert totals["redacted"] == 1 and totals["finished"] is True
