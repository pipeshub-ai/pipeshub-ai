"""The PostgreSQL record query without a server: its statements hold no value of a query, the index of the records not classified yet is spelled as the statement
spells it, and a scan stops between two windows when its time is up. The answers are checked on real stores in
``tests/integration/graph_db/test_record_query_real_backends.py`` and ``tests/integration/graph_db/postgres/test_record_query_pg.py``."""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import OrgContext, bind
from app.modules.attributes.claims import (
    UNREADABLE_NEEDLE,
    Unreadable,
    encode_map,
    unreadable,
)
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.attributes import AttributeBinding
from app.modules.retrieval.record_query.folded import RowFields
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import (
    Pushdown,
    PushedFacts,
    PushedLinks,
    PushedPeople,
    pushdown,
)
from app.services.graph_db.common.record_query_rows import (
    CLASSIFICATION_UNDECIDED,
    PUSHED_LIST_PROPERTIES,
    PUSHED_MAIL_PROPERTIES,
)
from app.services.graph_db.postgres import record_query as pg
from app.services.graph_db.postgres.kg.listing import Params
from app.utils import clock

if TYPE_CHECKING:
    from collections.abc import Callable

REVISIONS = Path(__file__).resolve().parents[5] / "db" / "versions" / "graph"
ORG = "0" * 24


def _online_indexes() -> dict[str, dict[str, Any]]:
    """The ``ONLINE_INDEXES`` of every graph revision, read without importing one (it imports alembic, which the services' unit environment does not install)."""
    found = {}
    for path in REVISIONS.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ONLINE_INDEXES" for t in node.targets) and isinstance(node.value, ast.List):
                for item in node.value.elts:
                    if isinstance(item, ast.Dict) and all(isinstance(v, ast.Constant) for v in item.values):
                        ix = ast.literal_eval(item)
                        found[ix["name"]] = ix
    return found


def test_the_index_of_records_not_classified_yet_is_spelled_as_the_statement_spells_it() -> None:
    # The planner takes a partial index only for a condition it can prove to imply the predicate: the same values, in a list of the same kind.
    ix = _online_indexes()["nodes_record_unclassified_c"]
    kind, status = ix["where"].split(" AND ", 1)
    assert (kind, ix["table"], ix["cols"]) == ("coll = 'records'", "graph.nodes", "org_id, (id COLLATE ucs_basic)")
    assert status.replace("doc->>", "r.doc->>") == pg._UNDECIDED
    none, *values = re.findall(r"'([A-Z_]+)'", status)
    assert none in values and tuple(values) == CLASSIFICATION_UNDECIDED      # a record with no status is not classified either
    assert pg._UNDECIDED in pg._UNDECIDED_SEED and "r.coll = 'records'" in pg._UNDECIDED_SEED


def test_the_seed_of_records_not_classified_yet_asks_for_an_order_only_its_index_gives() -> None:
    # The primary key (org_id, coll, id) also gives the records of an organisation in id order: asked for that order, the planner may read every record of the organisation
    # and filter (a PostgreSQL 17 run did, with the statistics of a first sync). ucs_basic order is given by no index whose predicate the seed's conditions imply but its own.
    assert re.search(r"ORDER BY r\.id COLLATE ucs_basic LIMIT \$2\s*$", pg._UNDECIDED_SEED), pg._UNDECIDED_SEED
    same_order = {name for name, ix in _online_indexes().items() if ix["table"] == "graph.nodes" and ix["cols"] == "org_id, (id COLLATE ucs_basic)"}
    assert same_order == {"nodes_record_unclassified_c", "nodes_record_refresh_intent"}
    assert "refreshIntentId' IS NOT NULL" in _online_indexes()["nodes_record_refresh_intent"]["where"]      # a condition the seed does not state
    for mark in ("commentersPartial", "authorsPartial"):
        assert mark not in pg._UNDECIDED_SEED


@pytest.mark.parametrize("mark", ["commentersPartial", "authorsPartial"])
def test_the_probe_keeps_a_record_whose_mark_is_true_or_absent(mark: str) -> None:
    # Absent reads as true; JSON false alone drops the record. No seed and no index of its own: a filter on the question's scan.
    assert pg._partially_marked(mark) == f"r.doc->'{mark}' IS DISTINCT FROM 'false'::jsonb"
    assert not hasattr(pg, "_PARTIAL_MARK_SEEDS")


def test_the_marked_records_go_down_as_a_condition_too() -> None:
    p = Params([ORG, None, None, None])
    where = pg._conditions(Pushdown(partial_mark="commentersPartial", record_types=["TICKET"]), p, ["app"], None, None)
    assert where is not None and pg._partially_marked("commentersPartial") in where
    assert pg._partially_marked("commentersPartial") not in (pg._conditions(Pushdown(record_types=["TICKET"]), Params([ORG, None, None, None]), ["app"], None, None) or "")


def test_the_index_the_seed_no_longer_reads_is_dropped() -> None:
    drops = []
    for path in REVISIONS.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ONLINE_DROPS" for t in node.targets):
                drops += ast.literal_eval(node.value)
    assert "graph.nodes_record_unclassified" in drops


# A value of each condition a query can push, none of which may reach a statement's text.
MARK = "x'); DROP TABLE graph.nodes; --"
EVERY = Pushdown(
    sources=[f"{MARK}source"], record_types=[f"{MARK}type"], created=[41_000_001, 41_000_002], updated=[41_000_003, 41_000_004],
    people=[PushedPeople(edges=[f"{MARK}edge"], ids=[f"{MARK}person"])], role_missing=[[f"{MARK}role"]], organizations=[[f"{MARK}company"]],
    links=[PushedLinks(ids=[f"{MARK}link"], relation=f"{MARK}relation")], state_categories=[[f"{MARK}state"]],
    entities=[{"type": t, "id": f"{MARK}{t}"} for t in ("topic", "category", "record", "record_group", "person", "organization", "named_entity")],
    lists=[{"property": p, "values": [f"{MARK}{p}"]} for p in sorted(PUSHED_LIST_PROPERTIES)],
    attributes=[{"needle": f"{MARK}needle", "values": [f"{MARK}value"], "chunk": 9_041}],
    any_attributes=[[{"needle": f"{MARK}one", "values": []}, {"needle": f"{MARK}two", "values": [f"{MARK}v2"], "chunk": 9_042}]],
    mail=[{"properties": [p], "values": [f"{MARK}{p}"]} for p in sorted(PUSHED_MAIL_PROPERTIES)],
    any_mail=[[{"properties": ["fromAddress"], "values": [f"{MARK}from"]}, {"properties": ["toAddresses", "ccAddresses"], "values": [f"{MARK}to"]}]],
)


def test_no_value_of_a_query_is_written_into_its_statement() -> None:
    p = Params([ORG, None, None, None])
    where = pg._conditions(EVERY, p, [f"{MARK}app"], [{"apps": [f"{MARK}a"], "groups": [f"{MARK}g"], "records": [f"{MARK}r"]}], [f"{MARK}group"])
    assert where is not None and "DROP" not in where and "4100000" not in where and "904" not in where
    bound = " ".join(str(v) for v in p.values).upper()      # a list's values are compared in upper case; a mail's go as JSON text
    for text in ("source", "type", "edge", "person", "role", "company", "link", "relation", "state", "topic", "named_entity", "labels", "needle", "value", "two", "v2", "app", "group",
                 "fromAddress", "threadId", "from", "to"):
        assert f"{MARK}{text}".upper() in bound, text
    assert {41_000_001, 41_000_002, 41_000_003, 41_000_004} <= {v for v in p.values if isinstance(v, int)}
    # Every placeholder of the text is bound, and nothing is bound that the text does not use.
    used = {int(n) for n in re.findall(r"\$(\d+)", where)}
    assert used == {1, *range(5, len(p.values) + 1)}


@pytest.mark.parametrize("level", [0, 1])
def test_no_value_of_a_walk_is_written_into_its_statement(level: int) -> None:
    spec: Any = {"ids": [f"{MARK}root"], "record_types": [f"{MARK}type"], "link_relations": [f"{MARK}relation"], "link_direction": "any", "depth": 9_043}
    sql, args = pg._walk_level(spec, [f"{MARK}frontier"], 9_044, first=level == 0)
    assert "DROP" not in sql and "904" not in sql
    assert args[:3] == [[f"{MARK}frontier"], [f"{MARK}type"], 9_044] and ([f"{MARK}relation"] in args) is (level == 0)
    assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 2))


async def test_no_value_of_a_row_read_is_written_into_its_statement() -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []
    tx = MagicMock(fetch=AsyncMock(side_effect=lambda sql, *args: sent.append((sql, args)) or []))
    store = pg.RecordQueryMixin.__new__(pg.RecordQueryMixin)
    store._q = lambda fn, _transaction, **_unit: fn(tx)
    facts = PushedFacts(people=[f"{MARK}person"], person_edges=[f"{MARK}edge"], organizations=[f"{MARK}company"], links=[f"{MARK}link"], parents=True)
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        await store.get_record_query_rows(ORG, admitted=AdmittedIds.for_system_job(ORG, [f"{MARK}record"]),
                                          pushdown=Pushdown(entities=[{"type": t, "id": f"{MARK}{t}"} for t in ("topic", "category", "organization")], facts=facts))
    ((sql, args),) = sent
    assert "DROP" not in sql
    for text in ("person", "edge", "company", "link", "record", "topic", "category", "organization"):
        assert f"{MARK}{text}" in str(list(args)).replace("\\'", "'"), text
    assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 1))


async def test_no_value_of_a_count_is_written_into_its_statement_and_each_is_read_once() -> None:
    sent: list[tuple[str, tuple[Any, ...]]] = []
    tx = MagicMock(fetch=AsyncMock(side_effect=lambda sql, *args: sent.append((sql, args)) or [{"held": '[["TICKET"], null, 2, []]', "n": 3}]))
    store = pg.RecordQueryMixin.__new__(pg.RecordQueryMixin)
    store._q = lambda fn, _transaction, **_unit: fn(tx)
    fields = RowFields((("recordType", f"{MARK}own"),), {"ticket": (("priority", f"{MARK}node"),)}, ("role", "id"), commenter_edges=True)
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        found = await store.count_record_query_rows(
            ORG, admitted=AdmittedIds.for_system_job(ORG, [f"{MARK}record", f"{MARK}record"]), fields=fields,
            pushdown=Pushdown(facts=PushedFacts(people=[f"{MARK}person"], person_edges=[f"{MARK}edge"])))
    assert found == [({"recordType": "TICKET", "ticket": None, "commenterEdges": 2, "people": []}, 3)]
    ((sql, args),) = sent
    assert "DROP" not in sql
    for text in ("own", "node", "person", "edge", "record"):
        assert f"{MARK}{text}" in str(list(args)).replace("\\'", "'"), text
    assert args[1] == [f"{MARK}record"]
    assert {int(n) for n in re.findall(r"\$(\d+)", sql)} == set(range(1, len(args) + 1))


def test_a_row_read_joins_every_type_node_and_fills_a_pull_requests_and_a_files_part() -> None:
    assert all(f"'{collection}'" in pg._TYPED_COLLECTIONS for collection, _ in pg._TYPED.values())
    pull = {"status": "MERGED", "stateCategory": "DONE", "labels": ["bug"], "milestone": "v2", "closedAtTimestamp": 1, "mergedAtTimestamp": 2}
    file = {"extension": "pdf", "isFile": True, "sizeInBytes": 10}
    row = pg._row("r1", {"recordType": "PULL_REQUEST"}, {"prs": pull, "files": file})
    assert row["pullRequest"] == {"status": "MERGED", "stateCategory": "DONE", "labels": ["bug"], "milestone": "v2", "closedAt": 1, "mergedAt": 2}
    assert row["file"] == {"extension": "pdf", "isFile": True, "sizeInBytes": 10}
    assert row["ticket"] is None


def test_the_prune_binds_the_unreadable_marker_as_an_asked_value_and_finds_it_in_the_lower_cased_stored_text() -> None:
    """A record holding the marker stays a candidate for any asked value: the marker's needle is one more bound value,
    matched as the others are, against the stored text in lower case. Checked on a server by the real-store prune test."""
    key = "jira-1/customfield_1"
    entry = pushdown(RecordQuery.model_validate({"where": [{"field": key, "in": ["High"]}]}),
                     AttributeBinding({key: AttributeDefinition(key=key, label="Severity", type=AttributeType.KEYWORD,
                                                                connector_name="JIRA", connector_id="jira-1")},
                                      frozenset({key})))["attributes"][0]
    p = Params([ORG, None, None, None])
    sql = pg._attribute_kept(p, entry)
    assert UNREADABLE_NEEDLE not in sql and "high" not in sql
    [asked] = [v for v in p.values if isinstance(v, list)]
    assert asked == sorted([UNREADABLE_NEEDLE, "high"])
    source = "coalesce(r.doc->>'sourceAttributes', '')"
    assert f"unnest(${p.values.index(asked) + 1}::text[]) AS v WHERE strpos(lower({source}), v) > 0" in sql
    assert f"strpos({source}, ${p.values.index(entry['needle']) + 1}) > 0" in sql
    stored = encode_map({key: unreadable(Unreadable.CUT)})
    assert entry["needle"] in stored and any(v in stored.lower() for v in asked)
    assert not any(v in encode_map({key: "Low"}).lower() for v in asked)


def test_a_type_no_record_can_be_connected_to_has_no_candidates() -> None:
    assert pg._conditions(Pushdown(entities=[{"type": "nonsense", "id": "x"}]), Params([ORG, None, None, None]), ["a"], None, None) is None


# ---- a scan that runs out of time -------------------------------------------------------------------------------------------------------------------------

class _Store:
    """Answers each statement of a scan by its tag; a window costs ``step`` seconds of the clock."""

    def __init__(self, now: list[float], step: float, records: list[str]) -> None:
        self.now, self.step, self.records, self.windows = now, step, records, 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if "kg.record_query_copied" in sql:
            return []
        assert "graph.record_query_in_org" in sql, sql
        self.windows += 1
        self.now[0] += self.step
        read = [r for r in self.records if r >= args[1]][:args[2]]
        return [{"id": r, "sort_ts": 7.0, "more": n == args[2]} for n, r in enumerate(read, 1)][:args[3]]


@pytest.fixture
def scan(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    monkeypatch.setattr(pg, "WINDOW_FIRST", 10)
    monkeypatch.setattr(pg, "_next_window", lambda _size, _seconds: 10)

    async def run(*, step: float, timeout: float | None, cap: int = 1_000, records: int = 95) -> tuple[Any, _Store]:
        now = [100.0]
        store = _Store(now, step, [f"r{i:04d}" for i in range(records)])
        provider = pg.RecordQueryMixin.__new__(pg.RecordQueryMixin)

        async def q(fn: Callable[..., Any], transaction: str | None, **opts: Any) -> Any:  # noqa: ANN401
            assert transaction is None and opts["isolation"] == "repeatable_read"
            return await fn(store)
        monkeypatch.setattr(provider, "_q", q, raising=False)
        with clock.use_monotonic(lambda: now[0]), bind(OrgContext(ORG, None, "job", "job:t", "t")):
            return await provider.get_record_query_candidates(ORG, connector_ids=["app"], pushdown=Pushdown(), scan_cap=cap, timeout_seconds=timeout), store
    return run


@pytest.mark.asyncio
async def test_a_scan_with_time_left_reads_every_window(scan: Callable[..., Any]) -> None:
    found, store = await scan(step=1.0, timeout=60)
    assert (len(found.keys), found.capped, store.windows) == (95, False, 10)
    # A window that ends with the last record is the last one: no other is read, and nothing is said to be left.
    found, store = await scan(step=9.0, timeout=22, records=20)
    assert (len(found.keys), found.capped, store.windows) == (20, False, 2)


@pytest.mark.asyncio
async def test_a_scan_stops_between_two_windows_when_its_time_is_up_and_says_so(scan: Callable[..., Any]) -> None:
    # 22 seconds are given: the windows stop at 20, the deadline of the caller that gave them.
    found, store = await scan(step=6.0, timeout=22)
    assert (store.windows, found.capped) == (4, True)
    assert {k.id for k in found.keys} == {f"r{i:04d}" for i in range(40)}
    # What the last window reads is whole, however late it is: nothing was left out.
    found, store = await scan(step=30.0, timeout=22, records=9)
    assert (store.windows, found.capped, len(found.keys)) == (1, False, 9)


def test_the_next_window_is_sized_by_how_long_the_last_took() -> None:
    assert pg._next_window(pg.WINDOW_FIRST, 0.01) == 4 * pg.WINDOW_FIRST      # quick: it grows, a step at a time
    assert pg._next_window(pg.WINDOW_MAX, 0.0) == pg.WINDOW_MAX
    assert pg._next_window(10_000, 1.0) == 5_000 and pg._next_window(10_000, 60.0) == 1_000 and pg._next_window(1, 60.0) == 1
    # A disk on which a record costs a millisecond: no window of the scan takes the 5 seconds a statement may run.
    size, longest = pg.WINDOW_FIRST, 0.0
    for _ in range(20):
        seconds = size * 0.001
        longest, size = max(longest, seconds), pg._next_window(size, seconds)
    assert longest == pg.WINDOW_FIRST * 0.001 < 3 and size == 500


@pytest.mark.asyncio
async def test_a_scan_past_its_cap_stops_and_a_scan_of_exactly_the_cap_is_whole(scan: Callable[..., Any]) -> None:
    found, store = await scan(step=0.0, timeout=60, cap=20)
    assert (len(found.keys), found.capped, store.windows) == (20, True, 3)
    found, _ = await scan(step=0.0, timeout=60, cap=95)
    assert (len(found.keys), found.capped) == (95, False)
    found, _ = await scan(step=0.0, timeout=None, cap=94)
    assert (len(found.keys), found.capped) == (94, True)


class _Slow:
    """A store in which each statement costs ``step`` seconds of the clock. Its one container holds ``pages`` full pages, and each record of a walk holds one more."""

    def __init__(self, step: float, pages: int = 0) -> None:
        self.now, self.step, self.pages, self.sent = 100.0, step, pages, []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        tag = re.search(r"pipeshub:(\S+)", sql)[1].split("record_query_")[-1]
        self.sent.append(tag)
        self.now += self.step
        n = self.sent.count(tag)
        if tag == "seed_groups":
            return [{"gid": "team", "id": f"r{n:03d}-{i:04d}"} for i in range(pg.PAGE)] if n <= self.pages else []
        if tag == "walk":
            return [{"id": f"level{n}", "parent": f"level{n - 1}", "connector": "app"}]
        return [{"id": f"in-org-{i}", "sort_ts": 1.0, "more": i == pg.WINDOW_FIRST} for i in range(pg.WINDOW_FIRST + 1)] if tag == "in_org" else []

    async def candidates(self, pushdown: Pushdown, timeout: float | None) -> Any:  # noqa: ANN401
        provider = pg.RecordQueryMixin.__new__(pg.RecordQueryMixin)
        provider._q = lambda fn, _transaction, **_unit: fn(self)
        with clock.use_monotonic(lambda: self.now), bind(OrgContext(ORG, None, "job", "job:t", "t")):
            return await provider.get_record_query_candidates(ORG, connector_ids=["app"], pushdown=pushdown, scan_cap=100_000, timeout_seconds=timeout)


@pytest.mark.asyncio
async def test_the_pages_of_a_container_stop_when_the_time_is_up_and_the_scan_says_so() -> None:
    """100 pages may be read of a container, and each statement may run for 5 seconds. What was read of it so far is no start: a record it lacks would be missing without a word."""
    team = Pushdown(containers=[["team"]])
    store = _Slow(step=0.0, pages=12)
    found = await store.candidates(team, 22)
    assert (store.sent.count("seed_groups"), found.capped) == (13, False) and "in_org" not in store.sent
    store = _Slow(step=6.0, pages=12)
    found = await store.candidates(team, 22)      # 22 seconds are given: it stops at 20, and one window is read as whenever the time is up
    assert store.sent == ["groups", "seed_groups", "seed_groups", "seed_groups", "in_org"] and found.capped


@pytest.mark.asyncio
async def test_a_walk_stops_between_two_levels_when_the_time_is_up_and_says_so() -> None:
    walk = Pushdown(walk={"ids": ["level0"], "record_types": ["TICKET"], "link_relations": [], "link_direction": "any", "depth": 8})
    store = _Slow(step=0.0)
    found = await store.candidates(walk, 22)
    assert (store.sent.count("walk"), len(found.walk), found.walk_capped) == (pg.walk_levels(walk), pg.walk_levels(walk), False)
    store = _Slow(step=6.0)
    found = await store.candidates(walk, 22)
    assert (store.sent.count("walk"), len(found.walk), found.walk_capped) == (4, 4, True)
    # The last level is whole, however late it is.
    walk["walk"]["depth"] = 2
    store = _Slow(step=8.0)
    found = await store.candidates(walk, 22)
    assert (store.sent.count("walk"), found.walk_capped) == (3, False)


def test_a_scan_of_marked_records_has_no_start_of_its_own() -> None:
    from tests.unit.services.graph_db.record_query_statements import sent_statements

    tags = set(sent_statements().values())
    assert "graph.record_query_seed_commenters_partial" not in tags
