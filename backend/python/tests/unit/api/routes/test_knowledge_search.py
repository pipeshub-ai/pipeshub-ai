"""Entity routes (app.api.routes.knowledge_search).

The access decisions are the shared ones (``entity_permissions``); these tests
check the routes hand them every result, return nothing the check refuses, and
take the caller from the session, never from the body.
"""
import asyncio
import json
import os
from collections.abc import Iterator
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import jsonschema
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

import app.edition_config  # noqa: F401  (the route module loads cleanly only after this)
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.api.routes import knowledge_search as ks
from app.core.org_context import OrgContext, bind
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityRecordPage,
)
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from tests.support.cursor_config import cursor_config
from tests.support.openapi_spec import openapi_spec
from tests.unit.agents.actions.knowledge_graph.policy_fakes import full_mode

ORG, USER, RID, VRID = "org-1", "user-1", "rec-1", "vrid-1"


@pytest.fixture(autouse=True)
def _signed_in(request: pytest.FixtureRequest) -> Iterator[None]:
    """The auth middleware binds the org context before a route runs; a test that asks for ``no_org_context`` runs without it."""
    if "no_org_context" in request.fixturenames:
        yield
        return
    with bind(OrgContext(ORG, USER, "user", "jwt", "req-1")):
        yield


@pytest.fixture
def no_org_context() -> None:
    """Marks a test that runs with no org context bound (see ``_signed_in``)."""


def _request(user: dict | None = None) -> MagicMock:
    request = MagicMock()
    request.state.user = {"orgId": ORG, "userId": USER} if user is None else user
    container = request.app.container
    container.logger.return_value = MagicMock()
    container.config_service.return_value = MagicMock()
    return request


# ---- entities ---------------------------------------------------------------
def _graph(accessible: bool) -> MagicMock:
    graph = MagicMock()
    graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers())
    graph.filter_accessible_virtual_record_ids = AsyncMock(return_value={VRID: RID} if accessible else {})
    graph.get_records_by_record_ids = AsyncMock(return_value=[{
        "_key": RID, "recordName": "orders.py", "recordType": "FILE", "connectorName": "DRIVE",
        "connectorId": "c1", "webUrl": "https://x.test/orders", "virtualRecordId": VRID,
        "origin": "CONNECTOR", "indexingStatus": "COMPLETED", "version": 0,
    }])
    graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
    # The record's app (c1), whose type the link rule reads.
    graph.get_document = AsyncMock(side_effect=lambda key, coll, *a, **k: {"_key": key, "type": "Drive"}
                                   if (key, coll) == ("c1", "apps") else None)
    graph.config_service = MagicMock()
    return graph


def _retrieval() -> MagicMock:
    retrieval = MagicMock()
    retrieval.blob_store.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [
        {"index": 0, "data": "def compute_invoice_total_v2(x):\n    return x",
         "code_metadata": {"start_line": 7, "end_line": 8, "kind": "function",
                           "qualified_name": "function:compute_invoice_total_v2", "language": "python"}},
    ]}})
    retrieval.blob_store.get_document_ids_by_virtual_record_ids = AsyncMock(return_value={})
    return retrieval


async def _fake_grep(**kwargs: dict) -> list[dict]:
    kwargs["found"][VRID] = {"virtual_record_id": VRID, "match_count": "1", "match_preview": "compute_invoice_total_v2"}
    return list(kwargs["found"].values())


async def _grep(accessible: bool, retrieval: MagicMock | None = None, **body) -> dict:
    body.setdefault("pattern", "compute_invoice_total_v2")
    with patch.object(ks, "run_pattern_match_with_llm_grep", _fake_grep), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value="https://pipes.test")):
        response = await ks.grep(_request(), ks.GrepQuery(**body), retrieval or _retrieval(), _graph(accessible))
    return json.loads(response.body)


async def test_grep_returns_line_matches_with_symbol_and_url() -> None:
    out = await _grep(True)
    assert out["totalRecords"] == 1
    record = out["records"][0]
    assert record["recordId"] == RID and record["webUrl"] == "https://x.test/orders"
    assert record["language"] == "python"
    match = record["matches"][0]
    assert match["line"] == 7 and match["symbol"]["name"] == "function:compute_invoice_total_v2"
    assert match["citation"] == {"recordId": RID, "blockIndex": 0, "line": 7}


async def test_grep_without_access_returns_no_records_and_never_reads_content() -> None:
    retrieval = _retrieval()
    with patch.object(ks, "run_pattern_match_with_llm_grep", _fake_grep), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)):
        response = await ks.grep(_request(), ks.GrepQuery(pattern="compute_invoice_total_v2"), retrieval, _graph(False))
    out = json.loads(response.body)
    assert out["records"] == [] and out["totalRecords"] == 0
    retrieval.blob_store.get_record_from_storage.assert_not_called()


@pytest.mark.parametrize("filters", [
    {"people": [{"roles": ["author"], "self": True}]},
    {"apps": ["c1"], "people": [{"roles": ["author"], "self": True}]},
])
async def test_grep_under_people_scans_nothing_and_says_it_is_incomplete(filters) -> None:
    """Grep cannot hold its matches to people, so under a people filter it lists nothing rather than records outside
    it, and says the answer is incomplete."""
    retrieval = _retrieval()
    ran = AsyncMock(side_effect=_fake_grep)
    with patch.object(ks, "run_pattern_match_with_llm_grep", ran), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value="https://pipes.test")):
        response = await ks.grep(
            _request(), ks.GrepQuery(pattern="compute_invoice_total_v2", filters=filters), retrieval, _graph(True),
        )
    out = json.loads(response.body)
    assert out["records"] == [] and out["totalRecords"] == 0
    assert out["coverage"]["complete"] is False and out["coverage"]["note"]
    ran.assert_not_called()
    retrieval.blob_store.get_record_from_storage.assert_not_called()


def test_grep_refuses_a_types_filter_as_an_unknown_key() -> None:
    """``types`` is not a filter key: refused before anything is searched, as any unknown key is."""
    with pytest.raises(ValueError, match="Unknown filter key"):
        ks.GrepQuery(pattern="x", filters={"types": ["pdf"]})


async def test_grep_path_globs_filter_after_the_access_check() -> None:
    assert (await _grep(True, paths=["*.py"]))["totalRecords"] == 1
    assert (await _grep(True, paths=["*.md"]))["totalRecords"] == 0


@pytest.mark.parametrize("pattern,use_regex", [
    (r"(a)\1", True), ("(", True), ("[a", True),
    # every spelling of a reference to an earlier group, and recursion
    ("(?P<n>a)(?P=n)", True), (r"(a)\g<1>", True), (r"(?P<n>a)\k<n>", True), ("(a)(?1)", True), ("(a)(?-1)", True),
    ("(?P<n>a)(?&n)", True), ("(a)(?R)", True),
])
def test_grep_refuses_patterns_it_cannot_run_safely(pattern, use_regex) -> None:
    with pytest.raises(HTTPException) as err:
        ks._grep_command(ks.GrepQuery(pattern=pattern, regex=use_regex))
    assert err.value.status_code == 400


@pytest.mark.parametrize("pattern", [
    "List<String>", "x -> y", "a => b", "a && b", "a || b", "a < b", "a > b", "<div>", "&amp;", "a;b", "$(x)", "`x`", "don't",
])
def test_grep_accepts_code_tokens(pattern) -> None:
    assert ks._grep_command(ks.GrepQuery(pattern=pattern))[0].startswith("grep -rci")


@pytest.mark.parametrize("pattern", ["compute_invoice_total_v2", "a.bcd", r"^\d+$", "ab", "café"])
@pytest.mark.parametrize("use_regex", [False, True])
@pytest.mark.parametrize("case_sensitive", [False, True])
def test_grep_command_is_one_the_explicit_command_rules_accept(pattern, use_regex, case_sensitive) -> None:
    from app.utils.pattern_match import (
        _explicit_command_error,
        validate_pattern_match_command,
    )

    command, _ = ks._grep_command(ks.GrepQuery(pattern=pattern, regex=use_regex, caseSensitive=case_sensitive))
    assert _explicit_command_error(command, readable_only=True) is None  # includes the listing-command checks
    assert _explicit_command_error(command, readable_only=False) is None
    # in the strict shape, so a scan is never put down to an unshaped command (the route passes no word index, and a test below asserts it)
    assert validate_pattern_match_command(command)[0]


def test_grep_command_is_a_fixed_string_of_plain_characters() -> None:
    assert ks._grep_command(ks.GrepQuery(pattern="a.bcd"))[0] == "grep -rciE -e 'bcd|\"isCompressed\": true' ."
    assert ks._grep_command(ks.GrepQuery(pattern="a.bcd", regex=True, caseSensitive=True))[0] == "grep -rcE -e 'bcd|\"isCompressed\": true' ."
    assert ks._grep_command(ks.GrepQuery(pattern=r"(?i)vxy\d+", regex=True, caseSensitive=True))[0] == "grep -rciE -e 'vxy|\"isCompressed\": true' ."
    assert ks._grep_command(ks.GrepQuery(pattern='say "hi"'))[0] == "grep -rciE -e 'ay |\"isCompressed\": true' ."
    assert ks._grep_command(ks.GrepQuery(pattern=r"^\d+$", regex=True))[0] == "grep -rciF -e '' ."
    assert ks._grep_command(ks.GrepQuery(pattern="ab"))[0] == "grep -rciE -e 'ab|\"isCompressed\": true' ."


# Python matches these decoded lines; the record file holds them as JSON.
_SUPERSET = [
    ("compute_invoice_total_v2", False, "x = compute_invoice_total_v2(a)"),
    (r"\d{4}-\d{2}", True, "date 2026-10 ok"),
    ("café", False, "un café noir"),
    ("CAFÉ", False, "un café noir"),
    ("Größe", False, "Die GRÖßE zählt"),
    ("déjà", False, "un déjà vu"),
    ("موعد", False, "ما هو موعد الاجتماع"),
    ("会議", False, "次の会議は月曜"),
    ('zz"qx', False, 'a zz"qx b'),
    ("(", False, "f(x)"),
    ("$(a", False, "echo $(a)"),
    ("`;", False, "a `; b"),
    ("ski", False, "a \u017f\u212ai b"),
    ("\\1", False, "a \\1 b"),
    ('say "hi"', False, 'print(say "hi")'),
    (r'say "hi"', True, 'print(say "hi")'),
    (r"C:\Users", False, r"path C:\Users\me"),
    (r"C:\\Users", True, r"path C:\Users\me"),
    ("^def ", True, "def main():"),
    ("main\\(\\)$", True, "def main()"),
    (r"\bfoo", True, "first line\nfoo starts the second"),
    ("a\tb", False, "a\tb"),
    (r"a\tb", True, "a\tb"),
    (r"caf\w", True, "café"),
    ("é{2}", True, "éé"),
    ("List<String>", False, "List<String> xs"),
    (r"x\s*->\s*y", True, "x  ->  y"),
    (r"(?:foo|bar)baz", True, "xbarbaz"),
    (r"ab+c", True, "abbbc"),
    (r"ab*c", True, "ac"),
    (r"a{2}b", True, "aab"),
    (r"(?<=x)yz", True, "xyz"),
    (r"[\w.]+@acme\.com", True, "me.me@acme.com"),
    ("a|b", True, "only b here"),
]


def _store(root, text: str) -> None:
    import uuid

    from app.modules.transformers.blob_storage import (
        _encode_record_json,
        _plain_envelope_bytes,
    )

    vrid = uuid.uuid4().hex[:24]
    record = {"block_containers": {"blocks": [{"index": 0, "data": text}]}}
    folder = root / "grp" / "Doc" / vrid
    folder.mkdir(parents=True)
    (folder / f"record_{vrid}.json").write_bytes(_plain_envelope_bytes(record, _encode_record_json(record), vrid))


@pytest.mark.parametrize("pattern,use_regex,text", _SUPERSET)
def test_grep_command_selects_every_record_the_line_matcher_matches(tmp_path, pattern, use_regex, text) -> None:
    """Real grep over a file written by the real blob writer, not over plain text."""
    import shlex
    import subprocess

    command, compiled = ks._grep_command(ks.GrepQuery(pattern=pattern, regex=use_regex))
    assert any(compiled.search(line) for line in text.splitlines()), "the probe line must match in Python"
    _store(tmp_path, text)
    out = subprocess.run(
        shlex.split(command), cwd=tmp_path, capture_output=True, text=True, check=False,
        env={**os.environ, "LC_ALL": "C.UTF-8"},
    )
    assert any(not line.endswith(":0") for line in out.stdout.splitlines()), (command, out.stdout)


@pytest.mark.parametrize("pattern", ["Größe", "déjà", "موعد", 'zz"qx', "("])
def test_a_short_or_non_ascii_literal_does_not_pick_every_record(tmp_path, pattern) -> None:
    import shlex
    import subprocess

    command, _ = ks._grep_command(ks.GrepQuery(pattern=pattern))
    _store(tmp_path, "nothing of the kind here")
    out = subprocess.run(
        shlex.split(command), cwd=tmp_path, capture_output=True, text=True, check=False,
        env={**os.environ, "LC_ALL": "C.UTF-8"},
    )
    assert all(line.endswith(":0") for line in out.stdout.splitlines()), out.stdout


def test_grep_ignores_case_of_non_ascii_text_whatever_the_host_locale(tmp_path, monkeypatch) -> None:
    from app.agents.actions.storage_search.storage_search import _run_subprocess

    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("LANG", "C")
    _store(tmp_path, "un CAFÉ noir")
    command, _ = ks._grep_command(ks.GrepQuery(pattern="café"))
    ok, out = asyncio.run(_run_subprocess(command, cwd=str(tmp_path)))
    assert ok and ":1" in out


# ---- entities ---------------------------------------------------------------
def _context() -> EntityAccessContext:
    return EntityAccessContext(
        org_id=ORG, user_key="user-key", app_level_app_ids=frozenset({"c1"}),
        record_level_app_ids=frozenset(), record_group_ids=frozenset(), app_names={"c1": "Drive"},
    )


def _patch_entity_state() -> object:
    return patch.object(ks, "_entity_state", AsyncMock(return_value={
        "org_id": ORG, "user_id": USER, "config_service": cursor_config(), "filters": {},
    }))


async def test_neighbors_lists_only_accessible_records_and_their_shared_entities() -> None:
    graph = MagicMock()
    graph.get_record_taxonomy_links = AsyncMock(return_value=[
        {"recordId": RID, "collection": "topics", "entityId": "t1", "name": "Orders"},
        {"recordId": RID, "collection": "topics", "entityId": "self", "name": "Self"},
    ])
    page = EntityRecordPage(records=[{"_key": RID, "recordName": "Doc", "recordType": "FILE", "connectorId": "c1"}], next_offset=None)
    with _patch_entity_state(), patch.object(ks, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=False)), \
         patch.object(ks, "load_entity_access_context", AsyncMock(return_value=_context())), \
         patch.object(ks, "list_accessible_entity_records", AsyncMock(return_value=page)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        response = await ks.entity_neighbors(
            _request(), ks.EntityNeighborsQuery(entityId="self", entityType="topic"), graph,
        )
    out = json.loads(response.body)
    assert [r["recordId"] for r in out["records"]] == [RID] and out["records"][0]["app"] == "Drive"
    assert out["relatedEntities"] == [{
        "entityId": "t1", "entityType": "topic", "name": "Orders", "relation": "belongsToTopic", "sharedRecords": 1,
    }]
    assert out["relationTypes"] == ["belongsToTopic"]


async def test_neighbors_without_readable_records_is_empty_and_reads_no_labels() -> None:
    graph = MagicMock()
    graph.get_record_taxonomy_links = AsyncMock()
    with _patch_entity_state(), patch.object(ks, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True)), \
         patch.object(ks, "load_entity_access_context", AsyncMock(return_value=_context())), \
         patch.object(ks, "list_accessible_entity_records", AsyncMock(return_value=EntityRecordPage([], None))), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        response = await ks.entity_neighbors(
            _request(), ks.EntityNeighborsQuery(entityId="secret", entityType="named_entity"), graph,
        )
    out = json.loads(response.body)
    assert out["records"] == [] and out["relatedEntities"] == []
    graph.get_record_taxonomy_links.assert_not_called()


@pytest.mark.parametrize("left_out", [False, True])
@pytest.mark.parametrize("page", [
    EntityRecordPage([], None), EntityRecordPage(records=[{"_key": RID, "recordName": "Doc", "recordType": "FILE", "connectorId": "c1"}], next_offset=None),
], ids=["none found", "found"])
async def test_neighbors_say_when_a_source_was_left_out(page: EntityRecordPage, left_out: bool) -> None:
    graph = MagicMock(get_record_taxonomy_links=AsyncMock(return_value=[]))
    with _patch_entity_state(), patch.object(ks, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=False)), \
         patch.object(ks, "load_entity_access_context", AsyncMock(return_value=replace(_context(), left_out=left_out))), \
         patch.object(ks, "list_accessible_entity_records", AsyncMock(return_value=page)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        response = await ks.entity_neighbors(_request(), ks.EntityNeighborsQuery(entityId="t", entityType="topic"), graph)
    assert json.loads(response.body).get("note") == (ks.SOURCES_LEFT_OUT_NOTE if left_out else None)


async def test_search_entities_returns_nothing_when_the_access_check_keeps_nothing() -> None:
    state = {"org_id": ORG, "user_id": USER, "config_service": MagicMock(), "filters": {},
             "entity_vector_store": MagicMock(), "graph_provider": MagicMock()}
    with patch.object(ks, "_entity_state", AsyncMock(return_value=state)), \
         patch("app.agents.actions.knowledge_graph.ops.entity_discovery.load_entity_access_context", AsyncMock(return_value=_context())), \
         patch("app.agents.actions.knowledge_graph.ops.entity_discovery.search_entities_for_user", AsyncMock(return_value=[])), \
         patch("app.agents.actions.knowledge_graph.ops.entity_discovery.knowledge_graph_policy_in", lambda _state: full_mode(named_entities=False)):
        response = await ks.search_entities(_request(), ks.EntitySearchQuery(query="payments"), MagicMock())
    assert json.loads(response.body)["results"] == []


async def test_search_entities_without_a_store_is_a_503_that_says_so() -> None:
    state = {"org_id": ORG, "user_id": USER, "config_service": MagicMock(), "filters": {}, "graph_provider": MagicMock()}
    with patch.object(ks, "_entity_state", AsyncMock(return_value=state)):
        with pytest.raises(HTTPException) as err:
            await ks.search_entities(_request(), ks.EntitySearchQuery(query="payments"), MagicMock())
    assert err.value.status_code == 503



def test_the_bodies_have_no_place_for_an_organisation_or_a_user() -> None:
    for model in (ks.EntitySearchQuery, ks.EntityNeighborsQuery):
        assert not {"orgId", "userId", "org_id", "user_id"} & set(model.model_fields)
    # a client that sends them anyway is not obeyed: they are dropped, not read
    body = ks.EntityNeighborsQuery.model_validate(
        {"entityId": "e", "entityType": "topic", "orgId": "someone-else", "userId": "someone-else"},
    )
    assert not hasattr(body, "orgId") and not hasattr(body, "userId")


async def test_no_organisation_context_is_a_401_and_reads_nothing_whatever_the_request_claims(no_org_context) -> None:
    graph = MagicMock()
    # the claims on the request are not read for the org: without a bound context there is no caller
    request = _request({"orgId": "someone-else", "userId": USER})
    with pytest.raises(HTTPException) as err:
        await ks.search_entities(request, ks.EntitySearchQuery(query="payments"), graph)
    assert err.value.status_code == 401
    with pytest.raises(HTTPException) as err:
        await ks.entity_neighbors(request, ks.EntityNeighborsQuery(entityId="e", entityType="topic"), graph)
    assert err.value.status_code == 401
    assert graph.method_calls == []


async def test_a_bound_context_without_a_user_is_a_401() -> None:
    with bind(OrgContext(ORG, None, "user", "jwt", "req-2")):
        with pytest.raises(HTTPException) as err:
            await ks.search_entities(_request({}), ks.EntitySearchQuery(query="payments"), MagicMock())
    assert err.value.status_code == 401


async def test_the_organisation_is_the_bound_one_not_the_one_in_the_claims() -> None:
    assert ks._user(_request({"orgId": "someone-else", "userId": "ignored"})) == (ORG, USER)


async def test_the_access_check_is_built_for_the_session_user() -> None:
    graph = MagicMock()
    seen = {}

    async def context(state: dict) -> EntityAccessContext:
        seen.update(org=state["org_id"], user=state["user_id"])
        return _context()

    state = {"org_id": ORG, "user_id": USER, "config_service": MagicMock(), "filters": {}}
    with patch.object(ks, "_entity_state", AsyncMock(return_value=state)),          patch.object(ks, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=False)),          patch.object(ks, "load_entity_access_context", context),          patch.object(ks, "list_accessible_entity_records", AsyncMock(return_value=EntityRecordPage([], None))),          patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        await ks.entity_neighbors(_request(), ks.EntityNeighborsQuery(entityId="e", entityType="topic"), graph)
    assert seen == {"org": ORG, "user": USER}


async def test_an_entity_type_the_search_does_not_cover_is_a_400() -> None:
    state = {"org_id": ORG, "user_id": USER, "config_service": MagicMock(), "filters": {}}
    with patch.object(ks, "_entity_state", AsyncMock(return_value=state)),          patch.object(ks, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=True)),          patch.object(ks, "SEARCHABLE_ENTITY_TYPES", frozenset({"topic"})):
        with pytest.raises(HTTPException) as err:
            await ks.entity_neighbors(_request(), ks.EntityNeighborsQuery(entityId="e", entityType="department"), MagicMock())
    assert err.value.status_code == 400


async def test_the_routes_serve_the_entity_types_the_labs_flags_allow() -> None:
    """The routes and an assistant turn decide the knowledge-graph mode alike."""
    request = _request()
    request.app.container.config_service.return_value = MagicMock()
    flags = MagicMock(tools=True, people_and_companies=False, named_entities=True)
    with patch("app.api.routes.chatbot.load_entity_vector_store", AsyncMock(return_value=None)), \
         patch("app.agents.agent_loop.knowledge_graph_policy.knowledge_graph_flags", AsyncMock(return_value=flags)):
        state = await ks._entity_state(request, MagicMock())
    policy = state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY]
    assert policy.mode is KnowledgeGraphMode.TAXONOMY and not policy.named_entities


async def test_neighbors_of_a_type_the_mode_leaves_out_is_a_400() -> None:
    off = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.OFF)
    with _patch_entity_state(), patch.object(ks, "knowledge_graph_policy_in", lambda _state: off):
        with pytest.raises(HTTPException) as err:
            await ks.entity_neighbors(_request(), ks.EntityNeighborsQuery(entityId="e", entityType="topic"), MagicMock())
    assert err.value.status_code == 400


@pytest.mark.parametrize("provider", ["neo4j", "arango"])
def test_both_graph_providers_answer_the_calls_the_routes_make(provider) -> None:
    """The routes call only these two provider methods besides the access check."""
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    cls = Neo4jProvider if provider == "neo4j" else ArangoHTTPProvider
    for name in ("get_record_taxonomy_links", "get_named_entities_for_record"):
        method = getattr(cls, name)
        assert callable(method) and not getattr(method, "__isabstractmethod__", False), (provider, name)
    assert not getattr(cls, "__abstractmethods__", frozenset())


def _validate(schema_name: str, payload: dict) -> None:
    """Check a payload against the published schema (resolved against the spec's own components)."""
    components = openapi_spec()["components"]
    jsonschema.validate(payload, {"$ref": f"#/components/schemas/{schema_name}", "components": components})


def _neighbors_graph(record: dict, **overrides) -> tuple[MagicMock, EntityRecordPage]:
    graph = MagicMock()
    graph.get_record_taxonomy_links = AsyncMock(return_value=[
        {"recordId": RID, "collection": "topics", "entityId": "t1", "name": "Orders"},
    ])
    graph.get_named_entities_for_record = AsyncMock(return_value=[])
    for name, value in overrides.items():
        setattr(graph, name, value)
    return graph, EntityRecordPage(records=[record], next_offset=1)


async def _neighbors(graph: MagicMock, page: EntityRecordPage, *, named: bool = False) -> JSONResponse:
    with _patch_entity_state(), patch.object(ks, "knowledge_graph_policy_in", lambda _state: full_mode(named_entities=named)), \
         patch.object(ks, "load_entity_access_context", AsyncMock(return_value=_context())), \
         patch.object(ks, "list_accessible_entity_records", AsyncMock(return_value=page)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        return await ks.entity_neighbors(
            _request(), ks.EntityNeighborsQuery(entityId="self", entityType="topic"), graph,
        )


async def test_the_neighbors_answer_matches_the_published_schema_and_dates_a_record_like_the_search_does() -> None:
    record = {"_key": RID, "recordName": "Doc", "recordType": "FILE", "connectorId": "c1",
              "sourceLastModifiedTimestamp": 1_777_500_000_000, "webUrl": "https://x/y"}
    graph, page = _neighbors_graph(record)
    out = json.loads((await _neighbors(graph, page)).body)
    _validate("EntityNeighborsResponse", out)
    row = out["records"][0]
    dates = {k: v for k, v in row.items() if k in {"modified", "dated", "fileModified", "uploaded"}}
    assert dates == {"modified": "2026-04-29"}
    # the same row, previewed by the search, carries the same key and text
    from app.agents.actions.knowledge_graph.ops.entity_discovery import _preview_row
    preview = _preview_row(record, _context(), None)
    assert {k: v for k, v in preview.items() if k in dates} == dates


async def _search_answer(
    hits: list, *, named: bool = False, wider: list | None = None, matching: set[str] | None = None, **body,
) -> tuple[dict, AsyncMock]:
    """What the route answers for ``hits`` (as the access check kept them), with named-entity extraction ``named``, and the search it ran.

    The route's own state and access context are built for real, so whatever the route leaves out of them (a turn's
    selection or bound) is left out here too; only the graph's answer about the caller's access is stubbed."""
    from app.modules.retrieval.selection_scope import SelectionScope

    ed = "app.agents.actions.knowledge_graph.ops.entity_discovery"
    ep = "app.modules.retrieval.entity_permissions"
    # ``wider``: what a search of every type finds when a type filter matched no name. A name
    # matches the query when it is in ``matching`` (every name does when that is None).
    search = AsyncMock(side_effect=[hits, wider or []])
    store = MagicMock()
    store.dense_similarities = AsyncMock(side_effect=lambda query, names: [
        0.9 if matching is None or n in matching else 0.2 for n in names
    ])
    with patch("app.api.routes.chatbot.load_entity_vector_store", AsyncMock(return_value=store)), \
         patch(f"{ep}._load_access_context", AsyncMock(return_value=_context())), \
         patch(f"{ep}._row_scopes", AsyncMock(return_value=(SelectionScope(),))), \
         patch(f"{ed}.search_entities_for_user", search), \
         patch(f"{ed}.knowledge_graph_policy_in", lambda _state: full_mode(named_entities=named)):
        response = await ks.search_entities(_request(), ks.EntitySearchQuery(query="acme", **body), MagicMock())
    return json.loads(response.body), search


async def test_the_search_answer_is_exactly_what_the_published_schema_documents() -> None:
    from app.modules.retrieval.entity_permissions import EntityHit, EntitySearchHits

    row = {"_key": RID, "recordName": "Doc", "recordType": "FILE", "connectorId": "c1"}
    found, _ = await _search_answer([
        EntityHit("u1", "person", "Ada", 0.9, [row], True),
        EntityHit("o1", "organization", "Acme", 0.8, [row], False),
        EntityHit(RID, "record", "Acme plan", 0.7, [row], False, indexing_status="QUEUED", indexed=False),
    ])
    empty, _ = await _search_answer([])
    cut_short, _ = await _search_answer(EntitySearchHits([EntityHit("o1", "organization", "Acme", 0.8, [row], False)],
                                                         incomplete=True))
    cut, _ = await _search_answer(EntitySearchHits([EntityHit("o1", "organization", "Acme", 0.8, [row], False)],
                                                   cut=[EntityHit("ne1", "named_entity", "Acme", 0.7, [row], False)] * 2))
    # A type filter (and a word that is no type) that matches no name: matches of other types are listed apart.
    other_types, _ = await _search_answer(
        [EntityHit("g1", "record_group", "Sales", 0.5, [], False)],
        wider=[EntityHit(RID, "record", "Acme plan", 0.7, [row], False)], matching={"Acme plan"},
        entityTypes=["record_group", "project"],
    )
    for payload in (found, empty, cut_short, other_types, cut):
        _validate("EntitySearchResponse", payload)
    schemas = openapi_spec()["components"]["schemas"]
    schema = schemas["EntitySearchResponse"]
    item = schemas["EntitySearchResult"]["properties"]
    # every field the route writes is documented, and every documented field is one the route writes
    assert set(found) | set(empty) | set(cut_short) | set(other_types) | set(cut) == set(schema["properties"])
    assert cut_short["incomplete"] is True and "incomplete" not in found
    assert cut["more"] is True and cut["moreByType"] == {"named_entity": 2} and "more" not in found
    assert [m["entityId"] for m in other_types["otherTypeMatches"]] == [RID]
    assert other_types["ignoredEntityTypes"] == ["project"]
    assert {k for r in found["results"] for k in r} == set(item)
    # the route never limits the search to part of the caller's sources, so it never says it did
    assert "scopeNote" not in empty
    with pytest.raises(jsonschema.ValidationError):
        _validate("EntitySearchResponse", {"results": [{"entityId": 1}]})


@pytest.mark.parametrize("types", [None, []])
async def test_no_entity_types_or_an_empty_list_searches_every_type(types) -> None:
    _, search = await _search_answer([], entityTypes=types)
    assert search.await_args_list[0].kwargs["entity_types"] is None


async def test_named_entity_alone_is_a_400_while_extraction_is_off_and_searched_while_it_is_on() -> None:
    with pytest.raises(HTTPException) as err:
        await _search_answer([], entityTypes=["named_entity"])
    assert err.value.status_code == 400 and "not enabled" in err.value.detail
    _, search = await _search_answer([], named=True, entityTypes=["named_entity"])
    assert search.await_args_list[0].kwargs["entity_types"] == ["named_entity"]


@pytest.mark.parametrize("failing", ["get_record_taxonomy_links", "get_named_entities_for_record"])
async def test_a_graph_database_error_while_labelling_is_the_documented_503_not_a_500(failing) -> None:
    graph, page = _neighbors_graph({"_key": RID, "recordName": "Doc", "connectorId": "c1"})
    setattr(graph, failing, AsyncMock(side_effect=ConnectionError("graph database is not connected")))
    with pytest.raises(HTTPException) as err:
        await _neighbors(graph, page, named=True)
    assert err.value.status_code == 503 and "try again" in err.value.detail
    assert "not connected" not in err.value.detail


@pytest.mark.parametrize(("error", "status"), [
    ({"status": "error", "message": "Entity search timed out", "retryable": True}, 503),
    ({"status": "error", "message": "Entity search is not available", "retryable": True}, 503),
    ({"status": "error", "message": "Unsupported entity_types ['x']; failed to match"}, 400),
    ({"status": "error", "message": "Named-entity search is not available on this plan"}, 400),
])
async def test_the_status_follows_what_the_search_reports_not_the_wording_of_its_message(error, status) -> None:
    state = {"org_id": ORG, "user_id": USER, "config_service": MagicMock(), "filters": {}}
    with patch.object(ks, "_entity_state", AsyncMock(return_value=state)), \
         patch.object(ks, "execute_search_entities", AsyncMock(return_value=(False, json.dumps(error)))):
        with pytest.raises(HTTPException) as err:
            await ks.search_entities(_request(), ks.EntitySearchQuery(query="payments"), MagicMock())
    assert err.value.status_code == status


async def test_the_search_marks_the_failures_that_are_retryable() -> None:
    from app.agents.actions.knowledge_graph.ops import entity_discovery as ed

    ok, text = await ed.execute_search_entities({"graph_provider": None}, "x")
    assert not ok and json.loads(text)["retryable"] is True
    ok, text = await ed.execute_search_entities(
        {"graph_provider": MagicMock(), "entity_vector_store": MagicMock(), "config_service": MagicMock(), "filters": {}},
        "x", ["galaxy"],
    )
    assert not ok and "retryable" not in json.loads(text)


# ---- no existence oracle ------------------------------------------------------
def _two_user_graph(readable: set[str]) -> MagicMock:
    graph = _graph(True)
    graph.filter_accessible_virtual_record_ids = AsyncMock(
        side_effect=lambda vrids, *a, **k: {v: f"rec-{v}" for v in vrids if v in readable},
    )
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda record_ids, org_id: [
        {"_key": r, "recordName": f"{r}.txt", "recordType": "FILE", "connectorName": "DRIVE", "connectorId": "c1",
         "virtualRecordId": r[4:], "origin": "CONNECTOR", "indexingStatus": "COMPLETED", "version": 0}
        for r in record_ids
    ])
    return graph


async def _grep_raw(raw_vrids: list[str], graph: MagicMock, **body) -> bytes:
    async def fake(**kwargs: dict) -> list[dict]:
        for v in raw_vrids:
            kwargs["found"][v] = {"virtual_record_id": v, "match_count": "1", "match_preview": "the marker"}
        return list(kwargs["found"].values())

    body.setdefault("pattern", "marker")
    with patch.object(ks, "run_pattern_match_with_llm_grep", fake), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        return (await ks.grep(_request(), ks.GrepQuery(**body), _retrieval(), graph)).body


@pytest.mark.parametrize("limit", [1, 2, 5])
async def test_grep_response_is_the_same_whether_or_not_an_unreadable_record_matches(limit) -> None:
    graph = _two_user_graph({"v-marker"})  # the caller reads the marker record, not the secret one
    without_secret = await _grep_raw(["v-marker"], graph, limit=limit)
    with_secret = await _grep_raw(["v-secret", "v-marker"], graph, limit=limit)
    many_secrets = await _grep_raw(["v-secret", "v-s2", "v-s3", "v-marker"], graph, limit=limit)
    assert without_secret == with_secret == many_secrets
    assert json.loads(with_secret)["coverage"] == {"complete": True}


async def test_grep_truncation_note_counts_only_readable_records() -> None:
    graph = _two_user_graph({"v-a", "v-b"})
    out = json.loads(await _grep_raw(["v-secret", "v-a", "v-b"], graph, limit=1))
    assert out["totalRecords"] == 1 and out["coverage"]["complete"] is False
    assert "more records matched" in out["coverage"]["note"]


async def test_grep_lists_only_records_that_match_and_reads_on_until_the_limit() -> None:
    """Grep picks records by a hint of the pattern; one that turns out not to match takes no place in the answer."""
    picked = [f"v-{i}" for i in range(30)] + ["v-real"]
    graph = _two_user_graph(set(picked) - {"v-3"})
    retrieval = _retrieval()

    async def stored(vrid: str, *_a: object, **_k: object) -> dict:
        return {"block_containers": {"blocks": [{"index": 0, "data": "the Größe" if vrid == "v-real" else "nothing"}]}}

    retrieval.blob_store.get_record_from_storage = AsyncMock(side_effect=stored)

    async def fake(**kwargs: dict) -> list[dict]:
        kwargs["found"].update({v: {"virtual_record_id": v, "match_count": "1", "match_preview": "Gr"} for v in picked})
        return list(kwargs["found"].values())

    with patch.object(ks, "run_pattern_match_with_llm_grep", fake), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        response = await ks.grep(_request(), ks.GrepQuery(pattern="größe", limit=2), retrieval, graph)

    out = json.loads(response.body)
    assert [(r["recordId"], r["matchCount"]) for r in out["records"]] == [("rec-v-real", 1)]
    assert out["coverage"] == {"complete": True}


async def test_grep_limit_applies_after_the_access_check() -> None:
    graph = _two_user_graph({"v-last"})
    out = json.loads(await _grep_raw([f"v-{i}" for i in range(30)] + ["v-last"], graph, limit=1))
    assert [r["recordId"] for r in out["records"]] == ["rec-v-last"]


async def test_grep_drops_apps_the_caller_cannot_reach_and_searches_nothing_if_none_remain() -> None:
    graph = _two_user_graph({"v-marker"})
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "mine"}, {"_key": "theirs"}])
    graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset({"mine"})))
    seen: list[dict] = []

    async def fake(**kwargs: dict) -> list[dict]:
        seen.append(kwargs["filters"])
        return []

    with patch.object(ks, "run_pattern_match_with_llm_grep", fake), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        await ks.grep(_request(), ks.GrepQuery(pattern="x", filters={"apps": ["mine", "theirs"]}), _retrieval(), graph)
        none = await ks.grep(_request(), ks.GrepQuery(pattern="x", filters={"apps": ["theirs"]}), _retrieval(), graph)
        empty = await ks.grep(_request(), ks.GrepQuery(pattern="x", filters={"apps": ["mine"]}), _retrieval(), graph)
    assert seen[0]["apps"] == ["mine"] and len(seen) == 2  # the unreachable-only request never ran a grep
    assert none.body == empty.body  # same answer as a reachable app with no match


# ---- one bounded request ------------------------------------------------------
async def test_grep_with_a_catastrophic_regex_returns_within_the_budget_and_says_it_is_incomplete() -> None:
    """End to end with the real line matcher: the answer says the time limit cut it. What makes it stop in time and
    keeps the event loop free is asserted structurally by the three tests after it; without the deadline this
    pattern does not finish before the test's timeout."""
    line = ",".join(f"v{j}" for j in range(60))
    retrieval = _retrieval()
    retrieval.blob_store.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [
        {"index": 0, "data": "\n".join([line] * 400)},
    ]}})
    with patch.object(ks, "run_pattern_match_with_llm_grep", _fake_grep), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        response = await ks.grep(
            _request(), ks.GrepQuery(pattern=r"(?:.*?,){40}x|v0_0", regex=True, timeBudgetMs=1000), retrieval, _graph(True),
        )
    out = json.loads(response.body)
    assert out["coverage"]["complete"] is False and "time limit" in out["coverage"]["note"]


def test_the_line_scan_observes_the_deadline_before_every_line() -> None:
    """A virtual clock that moves one unit per reading: with 100 lines and a deadline 3.5 units away, only the first lines are searched."""
    from app.utils import grep_lines

    class Clock:
        now = 0.0

        def monotonic(self) -> float:
            self.now += 1.0
            return self.now

    class CountingPattern:
        pattern = "needle"
        searched = 0

        def search(self, text: str, **kwargs: object) -> None:
            type(self).searched += 1

    blocks = [{"index": 0, "data": "\n".join(f"line {n}" for n in range(100))}]
    with patch.object(grep_lines, "time", Clock()):
        matches, total, _language, complete = grep_lines.find_matches(
            blocks, CountingPattern(), context_lines=0, max_matches=5, deadline=3.5,
        )
    assert complete is False and 1 <= CountingPattern.searched <= 4 and matches == [] and total == 0


async def test_the_line_scan_runs_in_a_worker_thread_not_on_the_event_loop() -> None:
    import threading

    from app.utils import grep_lines

    ran_in: list[int] = []

    def fake_find_matches(*args: object, **kwargs: object) -> tuple[list, int, None, bool]:
        ran_in.append(threading.get_ident())
        return [], 0, None, True

    with patch.object(grep_lines, "find_matches", fake_find_matches):
        await grep_lines.find_matches_bounded([], object(), context_lines=0, max_matches=1, deadline=None)
    assert ran_in and ran_in[0] != threading.get_ident()


async def test_the_route_hands_the_line_scan_one_deadline_of_the_time_budget() -> None:
    seen: dict[str, object] = {}

    async def fake_bounded(*args: object, **kwargs: object) -> tuple[list, int, None, bool]:
        seen.update(kwargs)
        return [], 0, None, False

    class FixedClock:
        @staticmethod
        def monotonic() -> float:
            return 1000.0

    with patch.object(ks, "time", FixedClock), patch.object(ks, "find_matches_bounded", fake_bounded), \
         patch.object(ks, "run_pattern_match_with_llm_grep", _fake_grep), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        response = await ks.grep(_request(), ks.GrepQuery(pattern="x", timeBudgetMs=2500), _retrieval(), _graph(True))
    assert seen["deadline"] == 1002.5
    assert json.loads(response.body)["coverage"]["complete"] is False


def test_grep_command_also_selects_records_stored_compressed(tmp_path) -> None:
    """Over the compression threshold the writer stores base64 zstd, which no prefilter can see."""
    import shlex
    import subprocess

    from app.modules.transformers.blob_storage import _json_utf8_bytes

    folder = tmp_path / "grp" / "Doc" / "abc"
    folder.mkdir(parents=True)
    (folder / "record_abc.json").write_bytes(
        _json_utf8_bytes({"isCompressed": True, "record": "KLUv/QBYxxxx", "virtualRecordId": "abc"}),
    )
    command, _ = ks._grep_command(ks.GrepQuery(pattern="needle in a haystack"))
    out = subprocess.run(shlex.split(command), cwd=tmp_path, capture_output=True, text=True, check=False)
    assert out.stdout.strip().endswith(":1"), out.stdout



# ---- bounds and identity of the grep route -----------------------------------
@pytest.mark.parametrize("body", [
    {"pattern": "x" * 501},
    {"pattern": "a\nb"},
    {"pattern": "a\x00b"},
    {"pattern": ""},
    {"pattern": "x", "limit": 101},
    {"pattern": "x", "timeBudgetMs": 31000},
    {"pattern": "x", "paths": ["a"] * 21},
])
def test_grep_bounds_the_pattern_and_the_size_of_the_work_and_the_answer(body) -> None:
    with pytest.raises(ValueError):  # pydantic's ValidationError is a ValueError
        ks.GrepQuery(**body)


def test_the_grep_body_has_no_place_for_an_organisation_or_a_user() -> None:
    assert not {"orgId", "userId", "org_id", "user_id"} & set(ks.GrepQuery.model_fields)


async def test_grep_with_no_organisation_context_is_a_401_and_reads_nothing(no_org_context) -> None:
    graph = _graph(True)
    with pytest.raises(HTTPException) as err:
        await ks.grep(_request({}), ks.GrepQuery(pattern="x"), _retrieval(), graph)
    assert err.value.status_code == 401
    assert graph.method_calls == []


async def test_grep_greps_the_readable_view_only_and_for_the_session_user() -> None:
    seen: dict = {}

    async def fake(**kwargs: dict) -> list[dict]:
        seen.update(kwargs)
        return []

    with patch.object(ks, "run_pattern_match_with_llm_grep", fake), \
         patch.object(ks, "check_pattern_match_eligible", AsyncMock(return_value=True)), \
         patch.object(ks, "resolve_frontend_url", AsyncMock(return_value=None)):
        await ks.grep(_request(), ks.GrepQuery(pattern="x"), _retrieval(), _graph(True))
    assert seen["readable_only"] is True and seen["max_records_per_connector"] == ks.MAX_RECORDS_PER_APP
    assert (seen["org_id"], seen["user_id"]) == (ORG, USER) and seen["retrieval_service"] is None


async def test_grep_never_returns_a_line_from_a_record_the_caller_cannot_read() -> None:
    """The storage grep matched a record (raw hit); the access check refuses it, so no line and no count leave."""
    out = await _grep(accessible=False)
    assert out["records"] == [] and out["totalRecords"] == 0
    assert RID not in json.dumps(out) and "return x" not in json.dumps(out)  # no id, no line of text


# ---- patterns that are expensive to compile -----------------------------------
@pytest.mark.parametrize("pattern", [
    "(?:(?:(?:(?:a{99}){99}){99}){99})",    # 33 characters: 23 s and 27 GB to compile
    "(?x)(?:(?:(?:(?:a{99}) {99}) {99}) {99})",   # verbose mode ignores the spaces that hide the nesting
    "(?x)(?:(?:(?:(?:a{99})\t{99})\t{99})\t{99})",
    "(?x:(?:(?:(?:a{99}) {99}) {99}) {99})",
    "(?ix)(?:(?:(?:(?:a{99}) {99}) {99}) {99})",
    "(?V1x)(?:(?:(?:(?:a{99}) {99}) {99}) {99})",
    "(?x)(?#c)a", "(?<n>a)", "(?-x)a", "(?s:a)", "(?(1)a|b)", "(?>a)", "(?|a|b)",
    "((((a{40}){40}){40}){40})",
    "(?:a{2}){3}",                           # a counted repeat inside a counted repeat
    "(a{1,2}b){2,3}",
    "a{101}", "a{1,101}", "a{101,}", "(?:ab){999}", "x{0,100000}",
])
def test_grep_refuses_costly_repeats_before_compiling_and_fast(pattern) -> None:
    # Refused before the compiler sees it, which is what keeps it fast: proved by the compiler never being called, not by
    # a 0.5 s wall-clock bound a busy runner can stretch.
    with patch.object(ks.regex, "compile", side_effect=AssertionError("the pattern reached the compiler")), \
            pytest.raises(HTTPException) as err:
        ks._grep_command(ks.GrepQuery(pattern=pattern, regex=True))
    assert err.value.status_code == 400


@pytest.mark.parametrize("pattern", [
    "a{100}", "a{2,100}", "a{3,}", "(?:ab|cd){50}", "(a|b)+c{5}d{5}", r"\\1", r"[{999}]", r"a\{999\}", r"\p{L}{5}",
    "x{,5}", "a{abc}", "(a{2})(b{2})", "(?P<x>a{2})", "(?:x)", r"\(?x", "(?i)abc", "(?i:abc){5}", "(?=a)b", "(?<!a)b", "(?!a)b", "(?<=a)b",
])
def test_grep_still_accepts_bounded_repeats_and_things_that_only_look_like_references(pattern) -> None:
    command, compiled = ks._grep_command(ks.GrepQuery(pattern=pattern, regex=True))
    assert command.startswith("grep ") and compiled is not None


def test_grep_does_not_scan_a_literal_pattern_for_repeats() -> None:
    command, compiled = ks._grep_command(ks.GrepQuery(pattern="a{9999}", regex=False))
    assert compiled.search("a{9999}")


async def test_the_answer_is_cut_at_its_size_limit_and_says_so() -> None:
    vrids = [f"v{i}" for i in range(10)]
    wide = [{"line": n, "text": "x" * 400, "before": [], "after": [], "blockIndex": 0} for n in range(50)]

    async def matcher(*args: object, **kwargs: object) -> tuple[list[dict], int, None, bool]:
        return [dict(m) for m in wide], 50, None, True

    with patch.object(ks, "MAX_RESPONSE_CHARS", 30_000), patch.object(ks, "find_matches_bounded", matcher):
        out = json.loads(await _grep_raw(vrids, _two_user_graph(set(vrids))))
    assert 1 <= len(out["records"]) < 10
    assert out["coverage"]["complete"] is False and "size limit" in out["coverage"]["note"]


async def test_a_record_with_too_much_text_is_not_searched_and_the_answer_says_so() -> None:
    retrieval = _retrieval()
    retrieval.blob_store.get_record_from_storage = AsyncMock(return_value={"block_containers": {"blocks": [
        {"index": 0, "data": "x" * 200},
    ]}})
    with patch.object(ks, "MAX_RECORD_CHARS", 100):
        out = await _grep(True, retrieval=retrieval)
    assert out["records"] == [] and out["coverage"]["complete"] is False
    assert "too large" in out["coverage"]["note"]


async def test_a_record_whose_stored_size_is_over_the_limit_is_not_loaded_at_all() -> None:
    retrieval = _retrieval()
    retrieval.blob_store.get_document_ids_by_virtual_record_ids = AsyncMock(return_value={VRID: {"fileSizeBytes": 401}})
    with patch.object(ks, "MAX_STORED_BYTES", 400):
        out = await _grep(True, retrieval=retrieval)
    retrieval.blob_store.get_record_from_storage.assert_not_awaited()
    assert out["records"] == [] and out["coverage"]["complete"] is False
    assert "too large" in out["coverage"]["note"]


def test_the_scan_is_linear_in_the_length_of_the_pattern() -> None:
    # 500 opening parentheses: refused by the scan, never reaching the compiler
    with patch.object(ks.regex, "compile", side_effect=AssertionError("the pattern reached the compiler")), \
            pytest.raises(HTTPException) as err:
        ks._grep_command(ks.GrepQuery(pattern="(" * 500, regex=True))
    assert err.value.status_code == 400 and "deeper" in err.value.detail
