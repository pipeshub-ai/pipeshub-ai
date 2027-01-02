"""GitHub issue label values with the personal GitHub connector on ``SOURCE_ATTRIBUTE_WRITERS``, on a real Neo4j, ArangoDB and
PostgreSQL.

The values are written as the connector writes them: the issue upsert records its version, then the label kit writes chunk 1
claims (``AttributeKit.write_first_chunk``). Ann, a member who is not an admin, asks through ``find_records``.

- A key she cannot see answers the same, word for word and with the same log lines, whatever the reason: a RESTRICTED key
  (a repository whose attribute the connector does not show to every reader), a key only records she cannot open hold,
  and a key nobody holds. That holds for a filter, rows, a count, a group, a sum, and describe by key and by name, and no
  label name of a record she cannot open appears anywhere.
- An open key gives an exact total over the records she can open.
- A value write leaves the record's content revision and indexing state as they were, so it starts no indexing.
- Taken off the list, the connector's keys stop answering: a stored value that is no longer refreshed reads unknown.

Environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD, ARANGO_IT_URL/ARANGO_IT_PASSWORD, PG_CORE_URL (scripts/prepare_pg_test_db.sh).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from itertools import zip_longest
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.knowledge_graph.ops import record_attributes as ra
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.sources.github import issue_labels
from app.connectors.sources.github.label_attributes import LabelAttributes
from app.core.org_context import OrgContext, bind
from app.models import entities
from app.models.entities import (
    FileRecord,
    PullRequestRecord,
    Record,
    RecordType,
    TicketRecord,
)
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.coverage import INDEXED
from app.modules.attributes.definition import Visibility
from app.modules.attributes.values_pass import ChunkRead, chunk_is_current
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import attributes as attr
from app.services.graph_db import attr_rev
from app.sources.client.github.github import GitHubResponse
from app.utils.clock import use_clock
from app.utils.logger import log_record_fields
from tests.integration.graph_db.test_record_query_attributes_real_backends import (
    _cleanup,
    _edge,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    connect_postgres,
)
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import assert_not_logged
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "github_label_values_it"
logger = logging.getLogger("github-label-values-it")
C = CollectionNames
NOW = 1_766_224_800_000  # 2025-12-20T10:00Z
VERSION = 1_766_000_000_000
SENTINEL_RESTRICTED, SENTINEL_HIDDEN = "zq-sentinel-restricted", "zq-sentinel-hidden"

#: Repository id -> (full name, shown to every reader, labels as (id, name)).
REPOS: dict[int, tuple[str, bool, list[tuple[int, str]]]] = {
    101: ("acme/web", True, [(11, "bug"), (12, "p1")]),
    102: ("acme/payroll", False, [(21, SENTINEL_RESTRICTED)]),
    103: ("acme/vault", True, [(31, SENTINEL_HIDDEN)]),
    104: ("acme/quiet", True, [(41, "unused")]),
}
#: Issue -> (repository, label ids, Ann can open it).
ISSUES: dict[str, tuple[int, list[int], bool]] = {
    "a": (101, [11], True),
    "b": (101, [11, 12], True),
    "c": (101, [12], False),
    "d": (102, [21], True),
    "e": (103, [31], False),
    "f": (104, [], True),
}


@dataclass
class World:
    graph: IGraphDBProvider
    org: str
    store: str
    app: str = ""
    definitions: dict[int, Any] = field(default_factory=dict)
    written: dict[str, dict[str, Any]] = field(default_factory=dict)

    def rid(self, name: str) -> str:
        return f"{self.org}-{name}"

    def key(self, repo: int) -> str:
        return self.definitions[repo].key


def _kit(w: World) -> Any:  # noqa: ANN401
    return issue_labels.attribute_kit_for(w.app, Connectors.GITHUB.value)


def _labels(repo: int, ids: list[int]) -> list[dict[str, Any]]:
    names = dict(REPOS[repo][2])
    return [{"id": i, "name": names[i]} for i in ids]


async def _seed(w: World) -> None:
    graph = w.graph
    w.app = f"{w.org}-app-github"
    found = _kit(w).definitions([issue_labels.repository_definition(r, name, _labels(r, [i for i, _ in labels]),
                                                                    shown_to_every_reader=shown)
                                 for r, (name, shown, labels) in REPOS.items()])
    w.definitions = {int(d.key.rsplit(":", 1)[1]): d for d in found.definitions}
    assert w.definitions[102].visibility is Visibility.RESTRICTED
    assert all(w.definitions[r].visibility is not Visibility.RESTRICTED for r in (101, 103, 104))
    await graph.batch_upsert_nodes([{"id": w.app, "orgId": w.org, "name": "GitHub", "type": "GITHUB", "appGroup": "GitHub",
                                     "scope": "personal", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
                                   C.APPS.value)
    ann = f"{w.org}-ann"
    await graph.batch_upsert_nodes([{"id": ann, "userId": ann, "orgId": w.org, "email": f"ann@{w.org}.test",
                                     "fullName": "Ann", "isActive": True}], C.USERS.value)
    await graph.batch_create_edges([_edge(ann, C.USERS.value, w.app, C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1)],
                                   C.USER_APP_RELATION.value)
    await graph.batch_upsert_records([_ticket(w, n) for n in ISSUES] + _others(w))
    held = [*ISSUES, *OTHERS]
    await graph.batch_create_edges([_edge(w.app, C.APPS.value, w.rid(n), C.RECORDS.value, relationshipType="PARENT_CHILD")
                                    for n in held], C.NODE_RELATIONS.value)
    await graph.batch_create_edges([_edge(w.rid(n), C.RECORDS.value, w.app, C.APPS.value) for n in held], C.BELONGS_TO.value)
    await graph.batch_create_edges([_edge(ann, C.USERS.value, w.rid(n), C.RECORDS.value, type="USER", role="READER")
                                    for n in [*(n for n, (_, _, readable) in ISSUES.items() if readable), *OTHERS]],
                                   C.PERMISSION.value)
    assert await _write_values(w, found)


def _ticket(w: World, name: str) -> TicketRecord:
    repo = ISSUES[name][0]
    return TicketRecord(
        id=w.rid(name), org_id=w.org, external_record_id=f"{repo}/issues/{name}", record_name=f"{name} issue",
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GITHUB, connector_id=w.app, version=1,
        external_record_group_id=f"{repo}-work-items",  # as the issue sweep files it (github_teams.issues)
        external_revision_id=f"rev-{name}", source_created_at=VERSION - 1000, source_updated_at=VERSION,
        source_version=VERSION, weburl=f"https://example.test/{name}", extraction_status=ProgressStatus.COMPLETED.value,
        indexing_status=ProgressStatus.COMPLETED.value, record_type=RecordType.TICKET, status="OPEN",
        source_status="open",
    )


#: Records of the same connector filed in acme/web that are no issue: a pull request (its labels are its own field) and a
#: file of the repository's code. Ann can open both; neither can hold a label key.
OTHERS = ("g", "h")


def _others(w: World) -> list[Record]:
    common = {"org_id": w.org, "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.GITHUB, "connector_id": w.app,
              "version": 1, "source_created_at": VERSION - 1000, "source_updated_at": VERSION,
              "indexing_status": ProgressStatus.COMPLETED.value}
    return [
        PullRequestRecord(id=w.rid("g"), record_name="g pull request", record_type=RecordType.PULL_REQUEST,
                          external_record_id="101/pull/7", external_record_group_id="101-pull-requests",
                          mime_type="text/markdown", **common),
        FileRecord(id=w.rid("h"), record_name="h.py", record_type=RecordType.FILE, external_record_id="101/blob/h.py",
                   external_record_group_id="101-code-repository", mime_type="text/x-python", is_file=True,
                   extension="py", size_in_bytes=64, **common),
    ]


async def _write_values(w: World, found: Any) -> bool:  # noqa: ANN401
    """Chunk 1 claims of every issue, as ``LabelAttributes.write_claims`` writes them after the upsert."""
    kit = _kit(w)
    reads = [ChunkRead(w.rid(n), kit.values(issue_labels.issue_record(repo, {"labels": _labels(repo, ids)}), found.fetched),
                       VERSION, found.read_gen) for n, (repo, ids, _) in ISSUES.items()]
    w.written = {r.record_id: dict(r.values) for r in reads}
    return await kit.write_first_chunk(GraphDataStore(logger, w.graph), found.fetched.values(), reads, logger)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    assert entities.writes_claims(Connectors.GITHUB), "the personal GitHub connector is on the writers list"
    assert attr_rev.ATTR_REV_WRITE
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            graph, _db, org = await stack.enter_async_context(connect_postgres(logger))
            w = World(graph, org, "postgres")
            await _seed(w)
            yield w
            return
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                           else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        if disconnect := getattr(graph, "disconnect", None):
            stack.push_async_callback(disconnect)
        if request.param == "arango":
            await graph.http_client.ensure_computed_values(C.RECORDS.value, attr_rev.ATTR_REV_COMPUTED_VALUES)
        org = f"org-ghv-{uuid.uuid4().hex[:10]}"
        w = World(graph, org, request.param)
        stack.push_async_callback(_cleanup, graph, org)
        await _seed(w)
        yield w


@pytest.fixture
async def ask(world: World, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """``find_records`` as Ann, over the real graph, with every GitHub key ``indexed`` (a finished label pass)."""
    run = _asker(world, monkeypatch)
    # What a process loads once, on its first question of a kind, is not part of any answer compared below.
    for warm in USES:
        await run(**_use(warm, world.key(104)))
    return run


def _asker(w: World, monkeypatch: pytest.MonkeyPatch, config: Any = None) -> Any:  # noqa: ANN401
    """``find_records`` as Ann. With ``config``, the catalog and its coverage are the ones stored there, read as every
    question reads them (``record_attributes.load_catalog``); without, every seeded key is ``indexed``."""
    context = EntityAccessContext(org_id=w.org, user_key=f"{w.org}-ann", app_level_app_ids=frozenset(),
                                  record_level_app_ids=frozenset({w.app}), record_group_ids=frozenset(),
                                  app_names={w.app: "GitHub"})
    every = list(w.definitions.values())

    async def coverage(connector_id: str) -> dict[str, str]:
        return {d.key: INDEXED for d in every if d.connector_id == connector_id}

    async def catalog(_state: object, asker: EntityAccessContext) -> ra.Catalog:
        return ra.Catalog(attr.visible(every, asker.app_ids), every, coverage)

    if config is None:
        monkeypatch.setattr(op, "load_catalog", catalog)
    monkeypatch.setattr(op, "load_entity_access_context", AsyncMock(return_value=context))
    monkeypatch.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
    monkeypatch.setattr(op, "remember_record_ids", MagicMock())
    monkeypatch.setattr(op, "note_retrieved_by", MagicMock())
    monkeypatch.setattr(op, "_caller_note", AsyncMock(return_value=""))
    state = _state()
    state["graph_provider"] = w.graph
    state["user_id"] = f"{w.org}-ann"
    state["current_time"] = "2025-12-20T10:00:00+00:00"
    state["timezone"] = "UTC"
    if config is not None:
        state["config_service"] = config

    async def run(**args: Any) -> tuple[bool, str]:  # noqa: ANN401
        with use_clock(NOW), bind(OrgContext(w.org, f"{w.org}-ann", "user", "jwt", "it")):
            return await op.execute_find_records(state, **args)

    return run


USES: list[dict[str, Any]] = [
    {"where": [{"field": "<k>", "in": ["bug"]}]},
    {"where": [{"field": "<k>", "missing": False}], "limit": 5},
    {"where": [{"field": "<k>", "missing": False}], "limit": 0},
    {"group_by": {"field": "<k>"}},
    {"aggregate": {"op": "sum", "field": "<k>"}},
    {"describe": ["<k>"]},
]
UNSEEN = {"restricted": 102, "only_hidden": 103, "nobody": 104}


def _use(use: dict[str, Any], key: str) -> dict[str, Any]:
    return json.loads(json.dumps(use).replace('"<k>"', json.dumps(key)))


#: Fields that measure the run rather than the question: they differ between two asks of the same question.
_TIMING_SUFFIXES = ("_ms", "_s", "_seconds")
#: What differs between two asks of the same question inside a line: its query id and a duration.
_PER_ASK = ((re.compile(r"\b[0-9a-f]{12}\b"), "<query>"), (re.compile(r"\bms=\d+"), "ms=<n>"))


def _lines(caplog: pytest.LogCaptureFixture, *, replace: dict[str, str]) -> list[tuple[str, int, str, str]]:
    """The product's own log lines, rendered with their arguments and fields (a count passed as an argument or a field
    is part of what the line says); a store driver's debug lines follow its connection pool, not the question."""
    out = []
    for r in caplog.records:
        if not r.name.startswith("app."):
            continue
        fields = ",".join(f"{k}={v}" for k, v in sorted(log_record_fields(r).items())
                          if not k.endswith(_TIMING_SUFFIXES))
        text = r.getMessage()
        for pattern, stand_in in _PER_ASK:
            text, fields = pattern.sub(stand_in, text), pattern.sub(stand_in, fields)
        for old, new in replace.items():
            text, fields = text.replace(old, new), fields.replace(old, new)
        out.append((r.name, r.levelno, text, fields))
    return out


#: The engine's scan lines (DEBUG ``candidates=``, INFO ``scanned=``) count what the store found before the access check
#: (``record_query/engine.py``), so a key a hidden record holds counts one more than a key nobody holds. Those lines go
#: to operators only and name no record or value; below WARNING the two keys are compared with the counts stood in for.
_PRE_ACCESS_COUNT = re.compile(r"\b(candidates|scanned)=\d+")


def _below_warning_counts_masked(answer: tuple[Any, ...]) -> tuple[Any, ...]:
    ok, text, lines = answer
    return ok, text, [(n, lv, _PRE_ACCESS_COUNT.sub(r"\1=<n>", m) if lv < logging.WARNING else m, f)
                      for n, lv, m, f in lines]


def _first_difference(a: tuple[Any, ...], b: tuple[Any, ...]) -> str:
    """Where two answers first differ, in full: pytest cuts a long list's diff to its first line."""
    if a[:2] != b[:2]:
        return f"reply {a[:2]!r} != {b[:2]!r}"
    for i, (x, y) in enumerate(zip_longest(a[2], b[2])):
        if x != y:
            return f"log line {i}: {x!r} != {y!r}"
    return "same"


def _free_of_hidden(text: str) -> None:
    assert SENTINEL_RESTRICTED not in text and SENTINEL_HIDDEN not in text
    assert "e issue" not in text and "c issue" not in text


@pytest.mark.parametrize("use", USES, ids=lambda u: json.dumps(u)[:48])
async def test_a_key_ann_cannot_see_answers_the_same_whatever_the_reason(
    world: World, ask: Any, caplog: pytest.LogCaptureFixture, use: dict[str, Any],  # noqa: ANN401
) -> None:
    answers = {}
    for reason, repo in UNSEEN.items():
        key = world.key(repo)
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            ok, text = await ask(**_use(use, key))
        _free_of_hidden(text)
        assert_not_logged(caplog.records, SENTINEL_RESTRICTED, SENTINEL_HIDDEN)
        answers[reason] = (ok, text.replace(key, "<k>"), _lines(caplog, replace={key: "<k>"}))
    assert answers["restricted"][0] is False
    # The reply and every line at WARNING and above are the same for all three. A key only hidden records hold and one
    # nobody holds also log the same lines at every level, but for the count of ``_PRE_ACCESS_COUNT``: both are checked
    # for a holder. A restricted key is refused
    # before that check, so it logs fewer INFO and DEBUG lines, none of which names a record or a value.
    assert {r: (ok, text, [x for x in lines if x[1] >= logging.WARNING]) for r, (ok, text, lines) in answers.items()} == {
        r: (*answers["nobody"][:2], [x for x in answers["nobody"][2] if x[1] >= logging.WARNING]) for r in answers}
    hidden, nobody = (_below_warning_counts_masked(answers[r]) for r in ("only_hidden", "nobody"))
    assert hidden == nobody, _first_difference(hidden, nobody)


async def test_describe_by_name_of_an_attribute_ann_cannot_see_answers_as_one_that_does_not_exist(
    world: World, ask: Any, caplog: pytest.LogCaptureFixture,  # noqa: ANN401
) -> None:
    """A restricted attribute is not in the catalog Ann reads, so its name is asked beside a name no attribute has, spelled
    one letter apart (the spelling fallback then treats the two alike). An attribute only hidden records hold is asked
    beside one nobody holds, with names of the same shape. Each pair gives the same reply and the same log lines."""
    pairs = [(f"labels ({REPOS[102][0]})", "labels (acme/payrolq)"),
             (f"labels ({REPOS[103][0]})", f"labels ({REPOS[104][0]})")]
    for pair in pairs:
        answers = []
        for asked in pair:
            caplog.clear()
            with caplog.at_level(logging.DEBUG):
                ok, text = await ask(describe=[asked])
            _free_of_hidden(text)
            answers.append((ok, text.replace(asked, "<n>"), _lines(caplog, replace={asked: "<n>"})))
        first, second = (_below_warning_counts_masked(a) for a in answers)
        assert first == second, (pair, _first_difference(first, second))


async def test_an_open_key_is_an_exact_total_over_the_issues_ann_can_open(world: World, ask: Any) -> None:  # noqa: ANN401
    key = world.key(101)
    ok, text = await ask(where=[{"field": key, "in": ["bug"]}], limit=0)
    # a and b hold bug; c holds p1 and Ann cannot open it either way.
    assert ok and text.splitlines()[0] == "Total: 2 matching records you can open (exact)", text
    ok, text = await ask(where=[{"field": key, "in": ["p1"]}])
    assert ok and text.splitlines()[0] == "Total: 1 matching records you can open (exact)", text
    _free_of_hidden(text)


async def test_the_values_are_stored_as_current_claims_on_every_store(world: World) -> None:
    assert world.written[world.rid("b")] == {world.key(101): ["11", "12"]}
    for name in ISSUES:
        record = await world.graph.get_document(world.rid(name), C.RECORDS.value)
        assert record is not None and chunk_is_current(record, 1), name
        assert (decode_map(record, SOURCE_ATTRIBUTES) or {}) == {k: v for k, v in world.written[world.rid(name)].items() if v}, name


async def test_a_value_write_leaves_the_content_revision_and_the_indexing_state(world: World) -> None:
    """A write of values alone: nothing a reindex is decided on moves, so no indexing event follows and nothing is embedded
    again (``DataSourceEntitiesProcessor._content_changed`` reads the revision and the file type)."""
    watched = ("externalRevisionId", "indexingStatus", "extractionStatus", "virtualRecordId", "version",
               "sourceLastModifiedTimestamp", "mimeType", "recordType")
    before = {n: await world.graph.get_document(world.rid(n), C.RECORDS.value) for n in ISSUES}
    found = _kit(world).definitions([issue_labels.repository_definition(101, "acme/web", _labels(101, [11, 12]),
                                                                        shown_to_every_reader=True)])
    reads = [ChunkRead(world.rid("a"), {world.key(101): ["12"]}, VERSION, found.read_gen)]
    assert await _kit(world).write_first_chunk(GraphDataStore(logger, world.graph), found.fetched.values(), reads, logger)
    after = {n: await world.graph.get_document(world.rid(n), C.RECORDS.value) for n in ISSUES}
    for n in ISSUES:
        assert {f: after[n].get(f) for f in watched} == {f: before[n].get(f) for f in watched}, n
    assert decode_map(after["a"], SOURCE_ATTRIBUTES) == {world.key(101): ["12"]}


async def test_off_the_list_the_connector_writes_no_values(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    key = world.key(101)
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    assert not entities.writes_claims(Connectors.GITHUB)
    ticket = _ticket(world, "a")
    ticket.source_attributes = {key: ["12"]}
    assert "sourceAttributes" not in ticket.to_arango_base_record()
    await world.graph.batch_upsert_records([ticket])
    stored = await world.graph.get_document(world.rid("a"), C.RECORDS.value)
    assert decode_map(stored, SOURCE_ATTRIBUTES) == {key: ["11"]}


async def test_off_the_list_its_keys_read_unknown_never_as_the_stored_values(
    world: World, ask: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    key = world.key(101)
    exact = await ask(where=[{"field": key, "in": ["bug"]}], limit=0)
    assert exact[1].splitlines()[0] == "Total: 2 matching records you can open (exact)"
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
    ok, text = await ask(where=[{"field": key, "in": ["bug"]}], limit=0)
    assert "Total: 2 matching records you can open (exact)" not in text, text
    assert "whose Labels (acme/web) is not known yet" in text, text
    logger.warning("github.values.rolled_back_answer ok=%s first_line=%s", ok, text.splitlines()[0] if text else "")
    _free_of_hidden(text)


async def test_issues_of_another_repository_are_outside_a_repository_s_label_key(world: World, ask: Any) -> None:  # noqa: ANN401
    """d (acme/payroll) and f (acme/quiet) hold no value for Labels (acme/web) because it is not their repository's
    field, and g (a pull request) and h (a code file) of acme/web because they are no issue: not because they lack a
    label. None is a ``missing`` match nor an unknown."""
    key = world.key(101)
    ok, text = await ask(where=[{"field": key, "missing": True}], limit=0)
    assert ok and "Total: 0 matching records you can open (exact)" in text.splitlines()[:2], text
    ok, text = await ask(group_by={"field": key})
    # They are grouped as outside the key, never as holding no label.
    assert ok and f"- ({key} does not apply): 4 (exact)" in text and f"(no {key})" not in text, text


async def test_a_label_pass_and_a_sweep_from_the_first_issue_make_a_total_exact(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector's own path, end to end: the label pass saves the catalog (``LabelAttributes.load``), each issue is
    given its values and its claims are written after the upsert, a sweep from the first issue completes, and coverage
    is recorded. The question then reads that catalog and coverage as every question does. Before coverage is recorded
    the key is not ``indexed``, and the same question is no total."""
    w = world
    config = InMemoryConfigService()
    c = MagicMock()
    c.connector_id, c.connector_name, c.config_service, c.logger = w.app, Connectors.GITHUB, config, logger
    c.repo_scope = SimpleNamespace(hides_by_grants=False)  # as the personal connector sets it
    c.repos = SimpleNamespace(git=None)
    c.sync_filters = None  # no sync window: a window keeps every key from ``indexed``
    c.data_entities_processor.org_id = w.org
    c.data_entities_processor.data_store_provider = GraphDataStore(logger, w.graph)
    c.record_sync_point = SimpleNamespace(read_sync_point=AsyncMock(return_value={}), update_sync_point=AsyncMock())

    async def ds_call(_method: object, owner: str, name: str, **kwargs: Any) -> Any:  # noqa: ANN401
        (repo_id,) = [r for r, (full_name, _, _) in REPOS.items() if full_name == f"{owner}/{name}"]
        page = _labels(repo_id, [i for i, _ in REPOS[repo_id][2]]) if kwargs["page"] == 1 else []
        return GitHubResponse(success=True, data=page)

    c.runtime.ds_call = ds_call
    repo = SimpleNamespace(id=101, full_name="acme/web", name="web", owner=SimpleNamespace(login="acme"), has_issues=True)
    labels = LabelAttributes(c)
    await labels.load([repo], complete=True)
    assert labels.found is not None and labels.found.fetched
    key = next(iter(labels.found.fetched.values())).key
    tickets = []
    for name in ("a", "b", "c"):
        ticket = _ticket(w, name)
        # A newer read than the claims the world seeded: those go stale with this upsert, so only a claim this pass
        # writes can make the chunk current again.
        ticket.source_version = ticket.source_updated_at = VERSION + 1
        labels.set_values(repo, {"labels": _labels(101, ISSUES[name][1])}, ticket)
        tickets.append(ticket)
    await w.graph.batch_upsert_records(tickets)
    for ticket in tickets:
        stored = await w.graph.get_document(ticket.id, C.RECORDS.value)
        assert stored is not None and not chunk_is_current(stored, 1), ticket.id
    assert await labels.write_claims(tickets)
    for name, ticket in zip(("a", "b", "c"), tickets, strict=True):
        stored = await w.graph.get_document(ticket.id, C.RECORDS.value)
        assert stored is not None and chunk_is_current(stored, 1), name
        assert decode_map(stored, SOURCE_ATTRIBUTES) == {key: sorted(str(i) for i in ISSUES[name][1])}, name
    run = _asker(w, monkeypatch, config)

    ok, text = await run(where=[{"field": key, "in": ["bug"]}], limit=0)
    assert ok and "(exact)" not in text.splitlines()[0], text

    await labels.sweep_done(repo, {}, from_first=True, claims_written=True)
    await labels.record_coverage()
    ok, text = await run(where=[{"field": key, "in": ["bug"]}], limit=0)
    assert ok and text.splitlines()[0] == "Total: 2 matching records you can open (exact)", text
