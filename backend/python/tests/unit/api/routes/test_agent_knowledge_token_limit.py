"""An agent's knowledge follows a token's knowledge limit on the routes that show and save agents.

Driven through the real routes over the in-memory graph (``tests/support/agent_routes.py``). The agent has four sources:
one the token's limit names whole, one it reaches through a folder, and two it does not name.
"""

from __future__ import annotations

import copy
import json
from inspect import iscoroutinefunction
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

import app.modules.agents.service.builders as builders
import app.modules.retrieval.selection_scope as selection_scope
from app.api.agent_knowledge_limit import CANNOT_RESTORE_VERSION_MESSAGE
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.agent_routes import (
    AGENTS,
    USERS,
    InMemoryGraph,
    as_user,
    make_client,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from fastapi.testclient import TestClient

WHOLE, PART, OUT, OUT_FOLDERS, NEW = "kb-whole", "kb-part", "kb-out", "kb-out-folders", "kb-new"
LIMIT = {"apps": [WHOLE, "kb-whole-2"], "recordGroups": [], "records": ["f-in"]}
FOLDERS = {"f-in": PART, "f-out": PART, "f-hidden": OUT_FOLDERS, "f-whole": WHOLE}
AGENT = "/api/v1/agent/shared"


def _folders(*ids: str) -> dict[str, Any]:
    return {"records": list(ids), "nodes": [{"id": i, "name": f"Title {i}", "nodeType": "folder"} for i in ids]}


SAVED: dict[str, dict[str, Any]] = {WHOLE: _folders("f-whole"), PART: _folders("f-in", "f-out"), OUT: {}, OUT_FOLDERS: _folders("f-hidden")}


@pytest.fixture(autouse=True)
def _clear_memo() -> Iterator[None]:
    selection_scope._memo.clear()
    yield
    selection_scope._memo.clear()


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    for key in (*SAVED, "kb-whole-2", NEW):
        g.add_node("apps", {"_key": key, "name": f"Name {key}", "type": "SLACK", "scope": "team", "orgId": "org-1",
                            "createdBy": "u-alice", "isConfigured": True})
    for key, app in FOLDERS.items():
        g.add_node("records", {"_key": key, "orgId": "org-1", "connectorId": app})
    for key, filters in SAVED.items():
        g.add_node("agentKnowledge", {"_key": f"k-{key}", "connectorId": key, "filters": json.dumps(filters), "filtersParsed": filters})
        g.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/shared", "_to": f"agentKnowledge/k-{key}"})
    # The list reads the sources from the agent itself here.
    g.add_agent("shared", "alice", knowledge=[
        {"connectorId": k, "name": f"Name {k}", "displayName": f"Name {k}", "type": "SLACK", "filters": json.dumps(f)} for k, f in SAVED.items()
    ])

    async def nodes(_org: str, *, group_ids: list[str], record_ids: list[str], **_: object) -> dict[str, Any]:
        return {"groups": [], "records": [{"id": i, "vrid": "", "connectorId": FOLDERS[i]} for i in record_ids if i in FOLDERS]}

    async def check_access(_user: str, _org: str, *, node_ids: Iterable[str] = (), scopes: Iterable[Any] = (), **_: object) -> AccessCheck:
        docs = g.nodes["records"]
        live = {i for i in node_ids if i in FOLDERS and not docs[i].get("isDeleted") and not docs[i].get("userCannotOpen")}
        inside = {i for i in live if all(s.admits({"id": i, "connectorId": FOLDERS[i]}) for s in scopes)}
        return AccessCheck(node_ids=frozenset(live), node_ids_in_scope=frozenset(inside))

    g.get_selection_nodes = AsyncMock(side_effect=nodes)
    g.check_access = AsyncMock(side_effect=check_access)
    return g


def _client(graph: InMemoryGraph, limit: dict[str, list[str]] | None = LIMIT) -> TestClient:
    """alice, the agent's owner, with a token limited to ``limit``."""
    token = {**USERS["alice"], "isOAuth": True, "oauthScopes": ["agent:read", "agent:write"], "knowledgeLimit": limit}
    return make_client(graph, extra_users={"alice": token})[0]


def _call(client: TestClient, method: str, path: str = AGENT, body: Any = None) -> Any:  # noqa: ANN401
    response = client.request(method, path, headers=as_user("alice"), json=body)
    assert response.status_code in (200, 201), response.text
    return response.json()


def _stored(graph: InMemoryGraph) -> dict[str, dict[str, Any]]:
    linked = {e["_to"].split("/", 1)[1] for e in graph.edges["agentHasKnowledge"]}
    docs = [d for k, d in graph.nodes["agentKnowledge"].items() if k in linked]
    return {d["connectorId"]: json.loads(d["filters"]) if isinstance(d["filters"], str) else d["filters"] for d in docs}


def _without_empty(stored: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """A save may add an empty list to a source's filters."""
    return {k: {f: v for f, v in filters.items() if v} for k, filters in stored.items()}


def _shown(knowledge: list[dict[str, Any]]) -> dict[str, str]:
    return {k["connectorId"]: k["name"] for k in knowledge}


SHOWN = {WHOLE: f"Name {WHOLE}", PART: f"Name {PART}", OUT: OUT, OUT_FOLDERS: OUT_FOLDERS}
HIDDEN_WORDS = {f"Name {OUT}", f"Name {OUT_FOLDERS}", "Title f-out", "Title f-hidden"}
VISIBLE_WORDS = {f"Name {WHOLE}", f"Name {PART}", "Title f-in", "Title f-whole"}


def _read(client: TestClient, what: str) -> tuple[Any, list[dict[str, Any]]]:
    if what == "agent":
        payload = _call(client, "GET")
        return payload, payload["agent"]["knowledge"]
    if what == "list":
        payload = _call(client, "GET", "/api/v1/agent/")
        return payload, payload["agents"][0]["knowledge"]
    payload = _call(client, "GET", f"{AGENT}/versions/1")
    return payload, payload["version"]["definition"]["knowledge"]


@pytest.mark.parametrize("what", ["agent", "list", "version"])
def test_a_limited_token_is_shown_a_source_outside_its_limit_by_its_id(graph: InMemoryGraph, what: str) -> None:
    _call(_client(graph, None), "GET", f"{AGENT}/versions")  # makes version 1
    payload, knowledge = _read(_client(graph), what)
    text = json.dumps(payload)
    assert _shown(knowledge) == SHOWN
    assert {w for w in HIDDEN_WORDS if w in text} == set() and {w for w in VISIBLE_WORDS if w in text} == VISIBLE_WORDS
    payload, knowledge = _read(_client(graph, None), what)
    assert _shown(knowledge) == {k: f"Name {k}" for k in SAVED}
    assert all(w in json.dumps(payload) for w in HIDDEN_WORDS | VISIBLE_WORDS)


def test_an_export_leaves_out_a_source_outside_the_limit(graph: InMemoryGraph) -> None:
    def names(limit: dict[str, list[str]] | None) -> set[str]:
        return {k["name"] for k in _call(_client(graph, limit), "GET", f"{AGENT}/export?version=draft")["agent"]["knowledge"]}
    assert names(None) == {f"Name {k}" for k in SAVED}
    assert names(LIMIT) == {f"Name {WHOLE}", f"Name {PART}"}


def _sources(*ids: str, **filters: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"connectorId": i, "filters": filters.get(i.replace("-", "_"), {})} for i in ids]


def _refused(graph: InMemoryGraph, method: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
    before = copy.deepcopy((graph.nodes, graph.edges))
    response = _client(graph).request(method, path, headers=as_user("alice"), json=body)
    # Reading an agent records its first version.
    assert method == "GET" or (graph.nodes, graph.edges) == before
    return response.status_code, response.json()


@pytest.mark.parametrize(("method", "path"), [("POST", "/api/v1/agent/create"), ("PUT", AGENT)])
@pytest.mark.parametrize("service_account", [False, True])
def test_a_source_outside_the_limit_is_refused_as_one_that_does_not_exist(
    graph: InMemoryGraph, method: str, path: str, service_account: bool,
) -> None:
    def refuse(source: str) -> tuple[int, Any]:
        body = {"name": "A", "isServiceAccount": service_account, "knowledge": _sources(WHOLE, source)}
        return _refused(graph, method, path, body)
    status, answer = refuse(NEW)
    assert status == 400
    assert json.dumps(answer).replace(NEW, "ID") == json.dumps(refuse("kb-made-up")[1]).replace("kb-made-up", "ID")


@pytest.mark.parametrize("filters", [{}, {"records": ["f-out"]}, {"records": ["f-in", "f-out"]}, {"records": ["f-made-up"]}])
def test_a_new_agent_takes_only_the_folders_the_limit_covers(graph: InMemoryGraph, filters: dict[str, Any]) -> None:
    assert _refused(graph, "POST", "/api/v1/agent/create", {"name": "A", "knowledge": _sources(PART, kb_part=filters)})[0] == 400
    # A folder elsewhere is refused under a source the limit names whole too.
    if filters:
        assert _refused(graph, "POST", "/api/v1/agent/create", {"name": "A", "knowledge": _sources(WHOLE, kb_whole=filters)})[0] == 400


def test_a_new_agent_with_sources_inside_the_limit_is_made(graph: InMemoryGraph) -> None:
    graph.edges["agentHasKnowledge"] = []
    _call(_client(graph), "POST", "/api/v1/agent/create", {"name": "A", "knowledge": _sources(WHOLE, PART, kb_part=_folders("f-in"))})
    assert _stored(graph) == {WHOLE: {}, PART: _folders("f-in")}


KEPT = {k: SAVED[k] for k in (PART, OUT, OUT_FOLDERS)}


@pytest.mark.parametrize("sent", [
    [], _sources("kb-whole-2"), _sources("kb-whole-2", PART, kb_part={"records": ["f-in"]}),
], ids=["nothing", "another source", "part of a source"])
def test_a_save_drops_no_source_the_token_does_not_cover(graph: InMemoryGraph, sent: list[dict[str, Any]]) -> None:
    _call(_client(graph), "PUT", body={"knowledge": sent})
    added = {"kb-whole-2": {}} if sent else {}
    assert _stored(graph) == {**KEPT, **added}  # the source it covers is its to remove


def test_a_save_of_what_the_token_was_shown_changes_nothing(graph: InMemoryGraph) -> None:
    client = _client(graph)
    shown = _call(client, "GET")["agent"]["knowledge"]
    _call(client, "PUT", body={"name": "Renamed", "knowledge": [{"connectorId": k["connectorId"], "filters": k["filters"]} for k in shown]})
    assert _without_empty(_stored(graph)) == SAVED and graph.nodes[AGENTS]["shared"]["name"] == "Renamed"


def _another_save(graph: InMemoryGraph, sources: dict[str, dict[str, Any]], number: int = 0) -> None:
    """What a save does to the agent's knowledge: new nodes in the place of the linked ones."""
    graph.edges["agentHasKnowledge"] = []
    for source, filters in sources.items():
        key = f"again-{number}-{source}"
        graph.add_node("agentKnowledge", {"_key": key, "connectorId": source, "filters": json.dumps(filters), "filtersParsed": filters})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/shared", "_to": f"agentKnowledge/{key}"})


def test_a_limited_save_keeps_what_another_save_changed_while_it_ran(graph: InMemoryGraph) -> None:
    begin, changed, pending = graph.begin_transaction, {**KEPT, OUT_FOLDERS: _folders("f-out"), NEW: {}}, [1]

    async def another_save_first(*args: object, **kwargs: object) -> object:
        if "agentHasKnowledge" in kwargs["write"] and pending:
            pending.pop()
            _another_save(graph, changed)
        return await begin(*args, **kwargs)

    graph.begin_transaction = another_save_first
    _call(_client(graph), "PUT", body={"knowledge": _sources("kb-whole-2")})
    assert _without_empty(_stored(graph)) == {**changed, "kb-whole-2": {}}


def test_a_limited_save_does_not_bring_back_what_was_taken_out_of_a_kept_source_meanwhile(graph: InMemoryGraph) -> None:
    # The removal of a collection takes its id out of the filters of a source and leaves the source its key.
    begin, narrowed = graph.begin_transaction, _folders("f-in")

    async def another_write_first(*args: object, **kwargs: object) -> object:
        if "agentHasKnowledge" in kwargs["write"]:
            graph.nodes["agentKnowledge"][f"k-{PART}"].update({"filters": json.dumps(narrowed), "filtersParsed": narrowed})
        return await begin(*args, **kwargs)

    graph.begin_transaction = another_write_first
    _call(_client(graph), "PUT", body={"knowledge": _sources("kb-whole-2")})
    assert _without_empty(_stored(graph)) == {**KEPT, PART: narrowed, "kb-whole-2": {}}


def test_a_limited_save_whose_agent_keeps_changing_stores_nothing(graph: InMemoryGraph) -> None:
    begin, numbers = graph.begin_transaction, iter(range(100))

    async def another_save_first(*args: object, **kwargs: object) -> object:
        if "agentHasKnowledge" in kwargs["write"]:
            _another_save(graph, KEPT, next(numbers))
        return await begin(*args, **kwargs)

    graph.begin_transaction = another_save_first
    before = copy.deepcopy(graph.nodes[AGENTS]["shared"])
    refused = _client(graph).request("PUT", AGENT, headers=as_user("alice"), json={
        "name": "Renamed", "shareWithOrg": True, "toolsets": [{"name": "slack", "tools": [{"name": "send"}]}],
        "knowledge": _sources("kb-whole-2"),
    })
    assert refused.status_code == 409, refused.text
    assert _stored(graph) == KEPT
    assert graph.nodes[AGENTS]["shared"] == before
    assert not graph.edges.get("agentHasToolset")


def test_the_cap_is_checked_on_the_sources_a_limited_save_writes(graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    # The first list fits: another save adds a folder outside the limit, and the list worked out again does not.
    monkeypatch.setitem(FOLDERS, "f-late", OUT_FOLDERS)
    graph.add_node("records", {"_key": "f-late", "orgId": "org-1", "connectorId": OUT_FOLDERS})
    monkeypatch.setattr(builders, "max_selection_nodes", lambda: 3)
    begin, changed, pending = graph.begin_transaction, {**KEPT, OUT_FOLDERS: _folders("f-hidden", "f-late")}, [1]

    async def another_save_first(*args: object, **kwargs: object) -> object:
        if "agentHasKnowledge" in kwargs["write"] and pending:
            pending.pop()
            _another_save(graph, changed)
        return await begin(*args, **kwargs)

    graph.begin_transaction = another_save_first
    refused = _client(graph).request("PUT", AGENT, headers=as_user("alice"), json={"name": "Renamed", "knowledge": _sources("kb-whole-2")})
    assert (refused.status_code, "too many to search at once" in refused.text, pending) == (400, True, []), refused.text
    assert _stored(graph) == changed and graph.nodes[AGENTS]["shared"]["name"] != "Renamed"


@pytest.mark.parametrize(("again", "status"), [(False, 403), (True, 409)], ids=["one other save", "saves without end"])
def test_a_refused_rollback_of_a_limited_token_leaves_the_draft_as_it_is(graph: InMemoryGraph, again: bool, status: int) -> None:
    owner = _client(graph, None)
    _call(owner, "GET", f"{AGENT}/versions")  # version 1
    _call(owner, "PUT", body={"name": "Draft"})
    begin, numbers = graph.begin_transaction, iter(range(100))
    left = SAVED if again else {**SAVED, NEW: {}}

    async def another_save_first(*args: object, **kwargs: object) -> object:
        number = next(numbers) if "agentHasKnowledge" in kwargs["write"] else 1
        if again or number == 0:
            _another_save(graph, left, number)
        return await begin(*args, **kwargs)

    graph.begin_transaction = another_save_first
    before = copy.deepcopy(graph.nodes[AGENTS]["shared"])
    refused = _client(graph).request("POST", f"{AGENT}/versions/1/rollback", headers=as_user("alice"), json={})
    assert refused.status_code == status, refused.text
    assert graph.nodes[AGENTS]["shared"] == before and before["name"] == "Draft"
    assert _stored(graph) == left


def test_a_limited_save_holds_the_agent_before_it_compares_the_knowledge(graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    # Without the hold another save could commit after the comparison, and both would leave their sources.
    seen: list[str] = []

    def noted(name: str) -> None:
        call = getattr(graph, name)

        async def note(*args: object, **kwargs: object) -> object:
            if any(isinstance(a, str) and a.startswith("txn-") for a in (*args, kwargs.get("transaction"))):
                seen.append(name)
            return await call(*args, **kwargs)
        monkeypatch.setattr(graph, name, note)

    for name in ("update_node", "get_agent", "get_edges_from_node", "batch_upsert_nodes", "commit_transaction"):
        noted(name)
    _call(_client(graph), "PUT", body={"name": "Renamed", "knowledge": _sources("kb-whole-2")})
    assert seen[:2] == ["update_node", "get_agent"]
    assert seen.count("commit_transaction") == 1


def test_a_limited_save_reads_nothing_beside_its_open_transaction(graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch) -> None:
    # A store call without the transaction takes a second connection while this save holds its first.
    opened: set[object] = set()
    beside: list[str] = []
    begin = graph.begin_transaction

    async def begun(*args: object, **kwargs: object) -> object:
        transaction = await begin(*args, **kwargs)
        opened.add(transaction)
        return transaction

    def ended(end: Any) -> Any:  # noqa: ANN401
        async def call(transaction: object) -> object:
            opened.discard(transaction)
            return await end(transaction)
        return call

    def watched(name: str, read: Any) -> Any:  # noqa: ANN401
        async def call(*args: object, **kwargs: object) -> object:
            if opened and not (opened & {*(a for a in args if isinstance(a, str)), kwargs.get("transaction")}):
                beside.append(name)
            return await read(*args, **kwargs)
        return call

    ends = {"begin_transaction": begun, "commit_transaction": ended(graph.commit_transaction), "rollback_transaction": ended(graph.rollback_transaction)}
    for name in dir(graph):
        if not name.startswith("_") and name not in ends and iscoroutinefunction(getattr(graph, name)):
            monkeypatch.setattr(graph, name, watched(name, getattr(graph, name)))
    for name, call in ends.items():
        monkeypatch.setattr(graph, name, call)
    _call(_client(graph), "PUT", body={"knowledge": _sources("kb-whole-2")})
    assert beside == []
    assert _without_empty(_stored(graph)) == {**KEPT, "kb-whole-2": {}}


def test_a_folder_in_the_trash_is_kept_by_a_limited_save(graph: InMemoryGraph) -> None:
    graph.nodes["records"]["f-hidden"]["isDeleted"] = True
    test_a_save_of_what_the_token_was_shown_changes_nothing(graph)


@pytest.mark.parametrize(("source", "filters"), [(PART, {}), (OUT_FOLDERS, {}), (OUT_FOLDERS, {"records": ["f-hidden", "f-out"]}), (OUT, {"records": ["f-in"]})])
def test_a_save_does_not_change_the_reach_of_a_source_the_token_does_not_cover(
    graph: InMemoryGraph, source: str, filters: dict[str, Any],
) -> None:
    assert _refused(graph, "PUT", AGENT, {"knowledge": [{"connectorId": source, "filters": filters}]})[0] == 400


def _save(graph: InMemoryGraph, source: str, filters: dict[str, Any]) -> None:
    graph.nodes["agentKnowledge"][f"k-{source}"].update(filters=json.dumps(filters), filtersParsed=filters)


@pytest.mark.parametrize("state", ["isDeleted", "userCannotOpen"])
def test_a_source_the_limit_names_whole_can_be_used_whole_though_its_folder_cannot_be_opened(graph: InMemoryGraph, state: str) -> None:
    graph.nodes["records"]["f-whole"][state] = True
    _call(_client(graph), "PUT", body={"knowledge": _sources(WHOLE)})
    assert _stored(graph) == {**KEPT, WHOLE: {}}


def test_a_source_the_limit_names_whole_can_be_removed_though_the_user_cannot_open_its_folder(graph: InMemoryGraph) -> None:
    graph.nodes["records"]["f-whole"]["userCannotOpen"] = True
    test_a_save_of_what_the_token_was_shown_changes_nothing(graph)
    _call(_client(graph), "PUT", body={"knowledge": []})
    assert _stored(graph) == KEPT


@pytest.mark.parametrize("limit", [None, LIMIT], ids=["no limit", "limit"])
def test_a_source_that_reaches_only_the_trash_comes_back_from_a_save_that_leaves_it_out(
    graph: InMemoryGraph, limit: dict[str, list[str]] | None,
) -> None:
    graph.nodes["records"]["f-whole"]["isDeleted"] = True
    _call(_client(graph, limit), "PUT", body={"knowledge": []})
    assert _stored(graph)[WHOLE]["records"] == ["f-whole"]


@pytest.mark.parametrize("other", [
    {"connectorId": OUT_FOLDERS}, {"orgId": "org-2"}, None,
], ids=["in another source", "in another organization", "not found"])
@pytest.mark.parametrize("state", ["isDeleted", "userCannotOpen"])
def test_a_source_that_reaches_a_folder_not_known_to_lie_in_it_stays_as_stored(
    graph: InMemoryGraph, other: dict[str, str] | None, state: str,
) -> None:
    _save(graph, WHOLE, _folders("f-whole", "f-hidden"))
    graph.nodes["records"]["f-hidden"].update({"connectorId": WHOLE, state: True, **(other or {})})
    if other is None:
        graph.nodes["records"].pop("f-hidden")
        graph.check_access = AsyncMock(return_value=AccessCheck(node_ids_in_scope=frozenset({"f-whole", "f-in"})))
    _call(_client(graph), "PUT", body={"knowledge": []})
    assert _without_empty(_stored(graph)) == {**KEPT, WHOLE: _folders("f-whole", "f-hidden")}
    assert _refused(graph, "PUT", AGENT, {"knowledge": _sources(WHOLE)})[0] == 400


@pytest.mark.parametrize("source", [WHOLE, PART])
@pytest.mark.parametrize("key", [{}, {"id": ""}], ids=["no id", "empty id"])
def test_a_saved_title_without_an_id_is_not_shown_and_not_lost(graph: InMemoryGraph, source: str, key: dict[str, str]) -> None:
    saved = {**SAVED[source], "nodes": [*SAVED[source]["nodes"], {**key, "name": "Title unknown", "nodeType": "folder"}]}
    _save(graph, source, saved)
    client = _client(graph)
    payload = _call(client, "GET")
    assert "Title unknown" not in json.dumps(payload) and "Title f-in" in json.dumps(payload)
    shown = [{"connectorId": k["connectorId"], "filters": k["filters"]} for k in payload["agent"]["knowledge"]]
    _call(client, "PUT", body={"knowledge": shown})
    assert _stored(graph)[source]["nodes"] == saved["nodes"]
    assert "Title unknown" in json.dumps(_call(_client(graph, None), "GET"))


def test_a_title_left_out_of_a_source_the_token_covers_is_not_lost(graph: InMemoryGraph) -> None:
    saved = {"records": ["f-whole"], "nodes": _folders("f-whole", "f-hidden")["nodes"]}  # f-hidden is titled, not reached
    _save(graph, WHOLE, saved)
    client = _client(graph)
    knowledge = _call(client, "GET")["agent"]["knowledge"]
    assert "Title f-hidden" not in json.dumps(knowledge)
    _call(client, "PUT", body={"knowledge": [{"connectorId": k["connectorId"], "filters": k["filters"]} for k in knowledge]})
    assert _stored(graph)[WHOLE]["nodes"] == saved["nodes"]


_LICENCE_TEXT = (
    "Without a license key, an agent that isn't bound to a service account searches as its creator, so it can use only "
    "sources everyone in the organization can see. Remove {}, or bind the agent to a service account."
)


@pytest.mark.parametrize("body", [{}, {"knowledge": []}], ids=["sources not sent", "sources left out"])
@pytest.mark.parametrize(("change", "text"), [
    ({"scope": "personal"}, "Personal sources ({}) can't be attached to an agent that runs as a service account."),
    ({"type": "KB"}, "Collections ({}) can be attached to a service-account agent only when it is bound to a service account."),
    ({"type": "DRIVE WORKSPACE"}, _LICENCE_TEXT),
], ids=["personal", "collection", "licence"])
def test_a_refused_conversion_names_a_source_outside_the_limit_by_its_id(
    graph: InMemoryGraph, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], change: dict[str, str], text: str,
) -> None:
    monkeypatch.setattr("app.modules.agents.service.agent_service.permission_sync_licensed", AsyncMock(return_value=False))
    for app in graph.nodes["apps"].values():
        app["type"] = "S3"
    # The source of each kind the token covers is refused by its name.
    for source in (OUT, WHOLE) if not body else (OUT,):
        graph.nodes["apps"][source].update(change)

    def refusal(limit: dict[str, list[str]] | None) -> str:
        sent = {"isServiceAccount": True, **body, **({"knowledge": _sources(OUT)} if body and limit is None else {})}
        response = _client(graph, limit).request("PUT", AGENT, headers=as_user("alice"), json=sent)
        assert response.status_code == 400, response.text
        return response.json()["detail"].removeprefix("Invalid request: ")
    named = [f"Name {WHOLE}"] if not body else []
    assert refusal(LIMIT) == text.format(", ".join([*named, OUT]))
    assert refusal(None) == text.format(", ".join([*named, f"Name {OUT}"]))


def test_a_save_without_a_limit_replaces_the_sources_as_before(graph: InMemoryGraph) -> None:
    _call(_client(graph, None), "PUT", body={"knowledge": _sources(NEW)})
    assert _stored(graph) == {NEW: {}}


def test_a_limited_token_restores_only_a_version_that_changes_nothing_outside_its_limit(graph: InMemoryGraph) -> None:
    owner, token = _client(graph, None), _client(graph)
    _call(owner, "GET", f"{AGENT}/versions")  # version 1: every source
    _call(token, "PUT", body={"knowledge": _sources("kb-whole-2")})  # version 2: what the token covers changed
    _call(token, "POST", f"{AGENT}/versions/1/rollback")
    assert _stored(graph) == SAVED
    _call(owner, "PUT", body={"knowledge": _sources(WHOLE)})
    assert _refused(graph, "POST", f"{AGENT}/versions/1/rollback", {}) == (403, {"detail": CANNOT_RESTORE_VERSION_MESSAGE})
    _call(owner, "PUT", body={"knowledge": _sources(WHOLE, NEW)})
    latest = _call(owner, "GET", f"{AGENT}/versions")["latestVersion"]
    assert _refused(graph, "POST", f"{AGENT}/versions/{latest - 1}/rollback", {})[0] == 403  # it would drop kb-new
    _call(owner, "POST", f"{AGENT}/versions/1/rollback")
    assert _stored(graph) == SAVED


@pytest.mark.parametrize("source", [OUT_FOLDERS, PART])
def test_a_limited_token_restores_no_version_that_reads_an_id_outside_its_limit_as_another_kind(graph: InMemoryGraph, source: str) -> None:
    _call(_client(graph, None), "GET", f"{AGENT}/versions")  # version 1 names the folders as records
    ids = SAVED[source]["records"]
    _save(graph, source, {"recordGroups": ids})
    assert _refused(graph, "POST", f"{AGENT}/versions/1/rollback", {}) == (403, {"detail": CANNOT_RESTORE_VERSION_MESSAGE})
    _save(graph, source, {"records": ids[::-1]})  # the same reach, written in another order
    _call(_client(graph), "POST", f"{AGENT}/versions/1/rollback")


def test_an_import_binds_a_source_outside_the_limit_as_one_that_does_not_exist(graph: InMemoryGraph) -> None:
    exported = _call(_client(graph, None), "GET", f"{AGENT}/export?version=draft")["agent"]
    source = {"type": "SLACK", "scope": "whole", "limitedItems": 0}

    def bind(name: str) -> tuple[list[Any], str]:
        made = _call(_client(graph), "POST", "/api/v1/agent/import", {"agent": {**exported, "knowledge": [{**source, "name": name}]}})
        return made["bound"], json.dumps(made["rebind"]).replace(name, "NAME")
    assert bind(f"Name {NEW}") == bind("No such source")
    assert bind("Name kb-whole-2")[0] == [{"kind": "knowledge", "name": "Name kb-whole-2"}]


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_a_limit_that_cannot_be_checked_is_a_503_and_writes_nothing(graph: InMemoryGraph, method: str) -> None:
    graph.check_access = AsyncMock(side_effect=ConnectionError("store down"))
    assert _refused(graph, method, AGENT, {"knowledge": []})[0] == 503
