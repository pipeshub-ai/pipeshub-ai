"""Filter and text, end to end, for each connector: the real connector syncs from the connectors simulator into a real
graph store, indexing is played by streaming each record, and a record query with a field filter and a text part is
answered as it ships. The answer must equal what the simulator serves: an exact count where the engine says the field
is exact, "at least" where it says so, and unknown where the connector does not write the field.

Each case seeds what it asks about through the vendor's own API or the simulator's operations (a few records with
known field values and a phrase no generated text holds), reads the truth back from the simulator as the connector
would, and scopes the connector to it where the connector has a filter for that. The text part runs the engine's text
step over the streamed text (``harness.StreamedText``); no vector store is started.

It needs a simulator (CONNSIM_URL), which no CI job serves, so scripts/graph_shards.py leaves it out of the graph shards
and it runs by hand. One simulator per run, since the simulators' paths overlap (``/graphql`` is Linear's and GitHub's); pick its case
with ``-k``:

  rtest-remote.sh --stores neo4j,postgres --sim main --sim-serve jira oss <branch> <label> -- \\
    tests/integration/graph_db/test_joint_connector_simulator.py -m integration -k jira

Served names (``connsim list``): jira, linear, github, confluence, notion, zendesk, slack.
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.sync import sync_runner
from app.core import org_context
from tests.integration.connector_sim.harness import (
    SIM,
    Org,
    Router,
    exact,
    phrase_count,
    point_google_at,
    sim_url,
    unpaced,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1200)]

logger = logging.getLogger("joint-connector-sim")
# Words no generated text holds, so the phrase's count is the seeded records alone.
PHRASE = "violet harbor kestrel"
LABEL = "joint-sim-flag"
# The simulator each case needs, by the word after ``test_`` in its name.
SERVED = {"jira": "jira", "linear": "linear", "github": "github", "confluence": "confluence", "notion": "notion",
          "zendesk": "zendesk", "slack": "slack", "box": "box",
          "dropbox": "dropbox", "drive": "google", "gmail": "gmail",
          "outlook": "graph"}


class Sim:
    """The simulator over HTTP: its control routes, and a vendor route as one account."""

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.http = httpx.AsyncClient(base_url=SIM, timeout=120, headers=headers or {})

    async def call(self, method: str, path: str, body: Any = None, *, headers: dict[str, str] | None = None,  # noqa: ANN401
                   form: dict[str, str] | None = None, ok: tuple[int, ...] = ()) -> Any:  # noqa: ANN401
        r = await self.http.request(method, path, json=body, data=form, headers=headers)
        if r.status_code >= 400 and r.status_code not in ok:
            raise AssertionError(f"simulator {method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.content and r.status_code != 204 else None


@pytest.fixture(params=["neo4j", "postgres"])
async def org(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    name = SERVED[request.node.originalname.split("_")[1]]
    if not sim_url(name):
        pytest.skip(f"set CONNSIM_URL to a simulator serving {name} (rtest-remote.sh --sim --sim-serve {name})")
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    async with contextlib.AsyncExitStack() as stack:
        if request.param == "postgres":
            provider, _db, org_id = await stack.enter_async_context(connect_postgres(logger))
            provider = provider._p
        else:
            try:
                provider = await connect_neo4j(logger, monkeypatch)
            except pytest.skip.Exception:
                raise
            except Exception as exc:
                backend_unavailable("neo4j", exc)
            org_id = f"org-joint-{uuid.uuid4().hex[:10]}"

            async def wipe() -> None:
                await provider.client.execute_query(
                    "MATCH (n) WHERE n.orgId = $org OR (n:Organization AND n.id = $org) DETACH DELETE n",
                    parameters={"org": org_id})
            stack.push_async_callback(wipe)
        with org_context.for_org(org_id, job="joint-connector-sim"):
            yield Org(provider, org_id, logger)


async def _ask_and_check(org: Org, asker: str, apps: list[str], where: list[dict[str, Any]], *, want: set[str],
                         marked: set[str], label: str) -> None:
    """The filter's matches are exactly ``want`` (record ids), counted exactly; the phrase is in exactly ``marked``
    of them, counted completely; ranked by the phrase, those come first."""
    result, outcome = await org.ask(asker, apps, {"where": where, "text": {"about": PHRASE, "phrases": [PHRASE]}})
    got = {str(r["record_id"]) for r in result.rows}
    matched = set(result.matched_ids)
    assert (result.total, exact(result)) == (len(want), True), (label, result.total, result.not_exact, result.unknown,
                                                                 result.stopped, sorted(matched ^ want)[:10])
    # Every match, not only the first page: past a page, the total and the phrase could agree with a wrong match.
    assert matched == want, (label, sorted(matched - want)[:5], sorted(want - matched)[:5])
    assert got <= want and len(got) == min(len(want), 50), (label, len(got), sorted(got - want)[:5])
    assert phrase_count(outcome, PHRASE) == (len(marked), True), (label, outcome)
    assert set(outcome.ranked[:len(marked)]) == marked, (label, outcome.ranked[:5], sorted(marked))


def _by_external(docs: list[dict[str, Any]]) -> dict[str, str]:
    return {str(d["externalRecordId"]): d["id"] for d in docs}


# ---- Jira Cloud ------------------------------------------------------------------------------------------------

JIRA_SA = "svc-pipeshub-sync@simcorp.example.com"
# The connector reaches a site by its Atlassian host name (its address guard refuses loopback).
ATLASSIAN_SITE = "http://joint-sim.atlassian.net"


def _atlassian(host: str) -> bool:
    host = (host or "").lower()
    return host.endswith(".atlassian.net") or host in ("api.atlassian.com", "auth.atlassian.com")


def _adf(text: str) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}


async def test_jira_status_and_label_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector

    Router(monkeypatch, _atlassian).install()
    basic = "Basic " + base64.b64encode(f"{JIRA_SA}:sim-token".encode()).decode()
    sim = Sim({"Authorization": basic})
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    people = [p for p in await sim.call("GET", "/_sim/users?detail=true") if p["email"] and p["account_type"] != "app"]
    await sim.call("POST", "/_sim/jira/mutate", [{"op": "user_email", "user": p["email"], "visible": True} for p in people])
    await org.setup([(p["email"], p["display_name"]) for p in people] + [(JIRA_SA, "Sync")])

    async def issues(jql: str) -> list[dict[str, Any]]:
        out, token = [], None
        while True:
            page = await sim.call("POST", "/rest/api/3/search/jql", {
                "jql": jql, "fields": ["project", "status", "labels"], "maxResults": 100,
                **({"nextPageToken": token} if token else {})})
            out += page["issues"]
            token = page.get("nextPageToken")
            if not token:
                return out

    keys = [p["key"] for p in await sim.call("GET", "/rest/api/3/project")]
    every = await issues(f"project in ({', '.join(keys)}) order by id")
    by_project: dict[str, list[dict[str, Any]]] = {}
    for i in every:
        by_project.setdefault(i["fields"]["project"]["key"], []).append(i)
    project = max(by_project, key=lambda k: len(by_project[k]))
    statuses: dict[str, list[dict[str, Any]]] = {}
    for i in by_project[project]:
        statuses.setdefault(i["fields"]["status"]["name"], []).append(i)
    status = max(statuses, key=lambda s: len(statuses[s]))
    assert len(statuses[status]) >= 3 and len(statuses) >= 2, {s: len(v) for s, v in statuses.items()}
    other = next(i for s, v in statuses.items() if s != status for i in v)
    # Two issues in the status and one outside it get the label and the phrase; a third in the status gets the label only.
    marked, label_only = statuses[status][:2], statuses[status][2]
    for issue in (*marked, other):
        await sim.call("PUT", f"/rest/api/3/issue/{issue['key']}", {"fields": {
            "labels": [*issue["fields"]["labels"], LABEL], "description": _adf(f"Seen near the dock: {PHRASE}.")}})
    await sim.call("PUT", f"/rest/api/3/issue/{label_only['key']}",
                   {"fields": {"labels": [*label_only["fields"]["labels"], LABEL]}})
    served = await issues(f"project = {project} order by id")
    in_status = {str(i["id"]) for i in served if i["fields"]["status"]["name"] == status}
    labelled = {str(i["id"]) for i in served if LABEL in i["fields"]["labels"]}
    assert labelled == {str(i["id"]) for i in (*marked, other, label_only)}

    connector = await org.add_connector(
        JiraConnector, Connectors.JIRA.value, "Atlassian",
        auth={"authType": "API_TOKEN", "baseUrl": ATLASSIAN_SITE, "email": JIRA_SA, "apiToken": "sim-token"},
        sync={"project_keys": {"operator": "in", "type": "list", "value": [project]}})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "TICKET"]
    ids = _by_external(docs)
    assert set(ids) == {str(i["id"]) for i in served}, (len(ids), len(served))
    await org.index(connector, kinds={"TICKET"})
    apps = [connector.connector_id]

    await _ask_and_check(org, JIRA_SA, apps, [{"field": "source_status", "in": [status]}],
                         want={ids[e] for e in in_status}, marked={ids[str(i["id"])] for i in marked}, label="status")
    await _ask_and_check(org, JIRA_SA, apps, [{"field": "labels", "in": [LABEL]}],
                         want={ids[e] for e in labelled}, marked={ids[str(i["id"])] for i in (*marked, other)},
                         label="label")
    await _ask_and_check(org, JIRA_SA, apps, [{"field": "labels", "in": [LABEL]}, {"field": "source_status", "in": [status]}],
                         want={ids[e] for e in labelled & in_status}, marked={ids[str(i["id"])] for i in marked},
                         label="label and status")


_CF = "com.atlassian.jira.plugin.system.customfieldtypes:"


def _kind(field: dict[str, Any]) -> str:
    return str((field.get("schema") or {}).get("custom") or "").removeprefix(_CF)


async def test_jira_custom_field_values_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """A site's own select, version picker and user picker, as values a record query filters on. Needs the simulator's
    custom-field catalogue (``--sim-env CONNSIM_JIRA_FIELDS=small``). The select and the version answer exactly what
    the simulator serves; the user picker finds exactly the issues naming the person, and a value naming anyone else
    is unknown, not a miss, since Jira keeps no list of the accounts it could not name."""
    from app.agents.actions.knowledge_graph.ops import record_attributes as ra
    from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
    from app.models import entities
    from app.modules.retrieval.record_query import attributes as attr
    from app.modules.retrieval.record_query.engine import run_record_query
    from app.modules.retrieval.record_query.model import RecordQuery
    from app.modules.retrieval.record_query.text_step import Match, run_text_step
    from app.services.graph_db.common.record_query_rows import has_searchable_text

    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    Router(monkeypatch, _atlassian).install()
    basic = "Basic " + base64.b64encode(f"{JIRA_SA}:sim-token".encode()).decode()
    sim = Sim({"Authorization": basic})
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    site = await sim.call("GET", "/rest/api/3/field")
    catalogue = [f for f in site if f.get("custom") and int(f["id"].rpartition("_")[2]) >= 11_000]
    if not catalogue:
        pytest.skip("the simulator serves no custom-field catalogue (--sim-env CONNSIM_JIRA_FIELDS=small)")
    people = [p for p in await sim.call("GET", "/_sim/users?detail=true") if p["email"] and p["account_type"] != "app"]
    await sim.call("POST", "/_sim/jira/mutate", [{"op": "user_email", "user": p["email"], "visible": True} for p in people])
    await org.setup([(p["email"], p["display_name"]) for p in people] + [(JIRA_SA, "Sync")])
    email_of = {p["account_id"]: p["email"].lower() for p in people if p.get("account_id")}

    by_kind: dict[str, list[dict[str, Any]]] = {}
    for f in catalogue:
        by_kind.setdefault(_kind(f), []).append(f)
    wanted = [k for k in ("select", "version", "userpicker") if k in by_kind]
    assert wanted == ["select", "version", "userpicker"], sorted(by_kind)

    async def issues(jql: str, fields: list[str]) -> list[dict[str, Any]]:
        out, token = [], None
        while True:
            page = await sim.call("POST", "/rest/api/3/search/jql", {
                "jql": jql, "fields": ["project", *fields], "maxResults": 100, **({"nextPageToken": token} if token else {})})
            out += page["issues"]
            token = page.get("nextPageToken")
            if not token:
                return out

    def value_of(kind: str, raw: Any) -> str | None:  # noqa: ANN401
        if not isinstance(raw, dict):
            return None
        return raw.get("accountId") if kind == "userpicker" else raw.get("value") if kind == "select" else raw.get("name")

    keys = [p["key"] for p in await sim.call("GET", "/rest/api/3/project")]
    candidates = [f for k in wanted for f in by_kind[k]]
    every = await issues(f"project in ({', '.join(keys)}) order by id", [f["id"] for f in candidates])
    # The select's field and project with the most issues holding one value; then, in that same project, the version
    # and user picker field and value with the most holders, so every filter asked has issues to find.
    chosen: dict[str, tuple[dict[str, Any], str, str]] = {}
    project: str | None = None
    for kind in wanted:
        best: tuple[int, dict[str, Any], str, str] | None = None
        for f in by_kind[kind]:
            counts: dict[tuple[str, str], int] = {}
            for i in every:
                pk = i["fields"]["project"]["key"]
                v = value_of(kind, i["fields"].get(f["id"]))
                if v and (project is None or pk == project) and (kind != "userpicker" or v in email_of):
                    counts[(pk, v)] = counts.get((pk, v), 0) + 1
            for (pk, v), n in counts.items():
                if best is None or n > best[0]:
                    best = (n, f, pk, v)
        assert best is not None and best[0] >= (2 if kind == "select" else 1), (kind, best and best[0])
        chosen[kind] = (best[1], best[2], best[3])
        project = project or best[2]
    assert project is not None
    fields = [c[0]["id"] for c in chosen.values()]
    served = await issues(f"project = {project} order by id", fields)
    select_field, _, select_value = chosen["select"]
    holders = [i for i in served if value_of("select", i["fields"].get(select_field["id"])) == select_value]
    assert len(holders) >= 2, len(holders)
    marked = holders[:2]
    for issue in marked:
        await sim.call("PUT", f"/rest/api/3/issue/{issue['key']}",
                       {"fields": {"description": _adf(f"Seen near the dock: {PHRASE}.")}})

    connector = await org.add_connector(
        JiraConnector, Connectors.JIRA.value, "Atlassian",
        auth={"authType": "API_TOKEN", "baseUrl": ATLASSIAN_SITE, "email": JIRA_SA, "apiToken": "sim-token"},
        sync={"project_keys": {"operator": "in", "type": "list", "value": [project]}})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "TICKET"]
    ids = _by_external(docs)
    assert set(ids) == {str(i["id"]) for i in served}, (len(ids), len(served))
    await org.index(connector, kinds={"TICKET"})
    apps = [connector.connector_id]
    context = await org.context(JIRA_SA)
    catalog = await ra.load_catalog({"config_service": org.config}, context)

    async def ask(where: list[dict[str, Any]], text: bool = False) -> Any:  # noqa: ANN401
        query = RecordQuery.model_validate({"limit": 50, "where": where,
                                            **({"text": {"about": PHRASE, "phrases": [PHRASE]}} if text else {})})
        binding = await catalog.covered(attr.bind(query, catalog.definitions))
        return await run_record_query(org.p, context, query, deadline_seconds=120, apps=apps, attributes=binding,
                                      people_and_companies=True)

    def key(field_id: str) -> str:
        return f"{connector.connector_id}/{field_id}"

    for kind in ("select", "version"):
        f, _, v = chosen[kind]
        want = {ids[str(i["id"])] for i in served if value_of(kind, i["fields"].get(f["id"])) == v}
        assert want, kind
        result = await ask([{"field": key(f["id"]), "in": [v]}])
        assert (result.total, exact(result)) == (len(want), True), (kind, result.total, result.unknown, result.not_exact)
        assert set(result.matched_ids) == want, kind
    with_text = await ask([{"field": key(select_field["id"]), "in": [select_value]}], text=True)
    assert set(with_text.matched_ids) == {ids[str(i["id"])] for i in holders}
    matches = [Match(str(r["_key"]), str(r["virtualRecordId"]) if r.get("virtualRecordId") else None,
                     has_searchable_text(r)) for r in with_text.matched_rows]
    outcome = await run_text_step(RecordQuery.model_validate({"text": {"about": PHRASE, "phrases": [PHRASE]}}).text,
                                  matches, org.text, approximate=with_text.approximate, limit=50, deadline_seconds=30)
    assert phrase_count(outcome, PHRASE) == (len(marked), True), outcome
    assert set(outcome.ranked[:len(marked)]) == {ids[str(i["id"])] for i in marked}

    person_field, _, account = chosen["userpicker"]
    named = [i for i in served if value_of("userpicker", i["fields"].get(person_field["id"])) == account]
    others = [i for i in served if (v := value_of("userpicker", i["fields"].get(person_field["id"]))) and v != account]
    assert named
    # The engine takes a person by id, as the tool hands it one after resolving a name or an email.
    result = await ask([{"field": key(person_field["id"]), "in": [org.user_key[email_of[account]]]}])
    linked = await org.p.get_connector_accounts(org.org, connector.connector_id, source_ids=[account])
    assert set(result.matched_ids) == {ids[str(i["id"])] for i in named}, (
        len(result.matched_ids), len(named), result.unknown, getattr(result, "notes", None), linked)
    assert result.total == len(named)
    assert result.unknown.get(key(person_field["id"]), 0) == len(others), (result.unknown, len(others))


# ---- Linear ----------------------------------------------------------------------------------------------------

# The generated workspace's viewer key (the simulator's tests/linear_world.py).
LINEAR_KEY = "lin_api_simulated_0000000000000000000000000000"
LINEAR_HOSTS = {"api.linear.app", "linear.app", "uploads.linear.app"}


async def test_linear_state_and_label_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.linear.connector import LinearConnector

    Router(monkeypatch, lambda h: (h or "").lower() in LINEAR_HOSTS).install()
    sim = Sim()
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("DELETE", "/_sim/linear/behaviours")
    await sim.call("POST", "/_sim/linear/reset")

    async def gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        out = await sim.call("POST", "/graphql", {"query": query, "variables": variables or {}},
                             headers={"Host": "api.linear.app", "Authorization": LINEAR_KEY})
        assert not out.get("errors"), out["errors"]
        return out["data"]

    viewer = (await gql("{ viewer { id email } }"))["viewer"]
    expected = await sim.call("GET", "/_sim/linear/expected?readers=sets")
    await org.setup([(u["email"], u["name"]) for u in expected["users"] if not u.get("app")])
    # A team of the test's own, so the truth is the seeded issues alone: (state, labelled, phrase) per issue.
    seeded = [("todo", True, True), ("todo", True, True), ("todo", True, False), ("todo", False, False),
              ("in_progress", False, False), ("done", True, True)]
    ops: list[dict[str, Any]] = [
        {"op": "add_team", "key": "jointsim", "name": "Joint Sim", "visibility": "public", "members": [viewer["id"]]},
        {"op": "add_label", "key": LABEL, "name": LABEL, "team": "jointsim"}]
    ops += [{"op": "add_issue", "key": f"jointsim-{n}", "team": "jointsim", "title": f"Joint issue {n}", "state": state,
             "labels": [LABEL] if labelled else [], "creator": viewer["id"],
             "description": f"Seen near the dock: {PHRASE}." if phrase else "Nothing of note."}
            for n, (state, labelled, phrase) in enumerate(seeded)]
    done = await sim.call("POST", "/_sim/linear/ops", ops)
    team_id = done["results"][0]["id"]
    served = (await gql("query($f: IssueFilter) { issues(first: 100, filter: $f) { nodes { id title state { name }"
                        " labels { nodes { name } } } } }", {"f": {"team": {"id": {"eq": team_id}}}}))["issues"]["nodes"]
    assert len(served) == len(seeded), served
    state_of = {i["id"]: i["state"]["name"] for i in served}
    labelled = {i["id"] for i in served if LABEL in {lb["name"] for lb in i["labels"]["nodes"]}}
    number = {i["id"]: int(i["title"].rsplit(" ", 1)[1]) for i in served}
    marked_ext = {i for i in number if seeded[number[i]][2]}

    connector = await org.add_connector(
        LinearConnector, Connectors.LINEAR.value, "Linear", auth={"authType": "API_TOKEN", "apiToken": LINEAR_KEY},
        sync={"team_ids": {"operator": "in", "type": "list", "value": [team_id]}})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "TICKET"]
    ids = _by_external(docs)
    assert set(ids) == set(state_of), (sorted(ids), sorted(state_of))
    await org.index(connector, kinds={"TICKET"})
    apps, asker = [connector.connector_id], viewer["email"]
    todo = {e for e, s in state_of.items() if s == "Todo"}

    await _ask_and_check(org, asker, apps, [{"field": "source_status", "in": ["Todo"]}], want={ids[e] for e in todo},
                         marked={ids[e] for e in marked_ext & todo}, label="state")
    await _ask_and_check(org, asker, apps, [{"field": "labels", "in": [LABEL]}], want={ids[e] for e in labelled},
                         marked={ids[e] for e in marked_ext}, label="label")
    await _ask_and_check(org, asker, apps, [{"field": "labels", "in": [LABEL]}, {"field": "source_status", "in": ["Todo"]}],
                         want={ids[e] for e in labelled & todo}, marked={ids[e] for e in marked_ext & todo},
                         label="label and state")


# ---- GitHub ----------------------------------------------------------------------------------------------------

GITHUB_HOSTS = {"api.github.com", "github.com", "private-user-images.githubusercontent.com"}
GITHUB_SYNC = "pipeshub-sync"


async def test_github_label_and_record_type_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector

    Router(monkeypatch, lambda h: (h or "").lower() in GITHUB_HOSTS).install()
    # The simulator serves no git smart-HTTP; the connector's API path reads the same content.
    monkeypatch.setenv("GITHUB_FULL_SYNC_CONTENT_SOURCE", "api")
    token = f"ghp_sim_{GITHUB_SYNC}"
    sim = Sim()
    api = {"Host": "api.github.com", "Authorization": f"token {token}"}
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    expected = await sim.call("GET", "/_sim/github/expected?content=0")
    # An account's address is its public one, else the one its organisation verified (the sync account has only that).
    address = {u["login"]: u.get("email") or u.get("corporate_email") for u in expected["users"]}
    await org.setup([(a, login) for login, a in address.items() if a])
    sync_email = address[GITHUB_SYNC]
    owner = next(o["login"] for o in expected["orgs"])
    name = f"joint-sim-{uuid.uuid4().hex[:6]}"
    # (title, state, labelled, phrase); the repository is the test's own, so these are its only issues.
    seeded = [("Joint issue 0", "open", True, True), ("Joint issue 1", "open", True, True),
              ("Joint issue 2", "open", True, False), ("Joint issue 3", "closed", True, True),
              ("Joint issue 4", "open", False, False)]
    await sim.call("POST", "/_sim/github/ops", [
        {"op": "add_repo", "owner": owner, "name": name, "key": name, "visibility": "private",
         "files": {"README.md": "# joint\n"}},
        *({"op": "add_issue", "repo": name, "title": t, "state": s, "labels": [LABEL] if lb else [],
           "body": f"Seen near the dock: {PHRASE}." if ph else "Nothing of note."} for t, s, lb, ph in seeded)])
    served = await sim.call("GET", f"/repos/{owner}/{name}/issues?state=all&per_page=100", headers=api)
    issues = {str(i["id"]): i for i in served if "pull_request" not in i}
    assert len(issues) == len(seeded), [i["title"] for i in served]
    labelled = {e for e, i in issues.items() if LABEL in {lb["name"] for lb in i["labels"]}}
    marked_ext = {e for e, i in issues.items() if PHRASE in (i.get("body") or "")}
    open_ = {e for e, i in issues.items() if i["state"] == "open"}

    sync_user = f"user-{org.user_key[sync_email.lower()]}"
    connector = await org.add_connector(
        GitHubTeamsConnector, Connectors.GITHUB_TEAMS.value, "Github", auth={"authType": "API_TOKEN", "token": token},
        sync={"repo_ids": {"operator": "in", "type": "select", "value": [f"{owner}/{name}"]}}, created_by=sync_user)
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "TICKET"]
    by_ext = _by_external(docs)
    # The connector keys an issue as <repository id>/issues/<number>.
    number_of = {str(i["number"]): e for e, i in issues.items()}
    ids = {number_of.get(k.rsplit("/", 1)[-1], k): v for k, v in by_ext.items()}
    assert set(ids) == set(issues), (sorted(by_ext), sorted(issues))
    await org.index(connector, kinds={"TICKET"})
    apps = [connector.connector_id]

    await _ask_and_check(org, sync_email, apps, [{"field": "labels", "in": [LABEL]}], want={ids[e] for e in labelled},
                         marked={ids[e] for e in marked_ext}, label="label")
    await _ask_and_check(org, sync_email, apps, [{"field": "labels", "in": [LABEL]}, {"field": "status", "in": ["OPEN"]}],
                         want={ids[e] for e in labelled & open_}, marked={ids[e] for e in marked_ext & open_},
                         label="label and open")


# ---- Confluence Cloud ------------------------------------------------------------------------------------------


async def test_confluence_record_type_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.atlassian.confluence_cloud.connector import (
        ConfluenceConnector,
    )

    Router(monkeypatch, _atlassian).install()
    basic = "Basic " + base64.b64encode(f"{JIRA_SA}:sim-token".encode()).decode()
    sim = Sim({"Authorization": basic})
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    people = [p for p in await sim.call("GET", "/_sim/users?detail=true") if p["email"] and p["account_type"] != "app"]
    await org.setup([(p["email"], p["display_name"]) for p in people] + [(JIRA_SA, "Sync")])

    async def listing(path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while path:
            page = await sim.call("GET", path)
            out += page["results"]
            path = (page.get("_links") or {}).get("next") or ""
        return out

    spaces = [s for s in await listing("/wiki/api/v2/spaces?limit=250") if s.get("type") != "personal"]
    space = spaces[0]
    # (kind, phrase): two pages and two blog posts hold the phrase, one blog post does not.
    seeded = [("pages", True), ("pages", True), ("blogposts", True), ("blogposts", True), ("blogposts", False)]
    made: dict[str, str] = {}
    for n, (kind, phrase) in enumerate(seeded):
        body = f"<p>Seen near the dock: {PHRASE}.</p>" if phrase else "<p>Nothing of note.</p>"
        out = await sim.call("POST", f"/wiki/api/v2/{kind}", {
            "spaceId": space["id"], "status": "current", "title": f"Joint {kind} {n} {uuid.uuid4().hex[:6]}",
            "body": {"representation": "storage", "value": body}})
        made[str(out["id"])] = kind
    marked_ext = {i for i, (kind, phrase) in zip(made, seeded, strict=True) if phrase}
    blogposts = {str(b["id"]) for b in await listing(f"/wiki/api/v2/spaces/{space['id']}/blogposts?limit=250")}
    pages = {str(p["id"]) for p in await listing(f"/wiki/api/v2/spaces/{space['id']}/pages?limit=250")}
    current = {str(p["id"]) for p in await listing(f"/wiki/api/v2/spaces/{space['id']}/pages?limit=250&status=current")}
    assert set(made) <= blogposts | current

    connector = await org.add_connector(
        ConfluenceConnector, Connectors.CONFLUENCE.value, "Atlassian",
        auth={"authType": "API_TOKEN", "baseUrl": ATLASSIAN_SITE, "email": JIRA_SA, "apiToken": "sim-token"},
        sync={"space_keys": {"operator": "in", "type": "list", "value": [space["key"]]}})
    await org.full_sync(connector)
    kinds = {"CONFLUENCE_PAGE", "CONFLUENCE_BLOGPOST"}
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") in kinds]
    ids = _by_external(docs)
    # Every current page and blog post is stored. Whether an archived one is stored is the archived case's
    # question (test_confluence_first_sync_holds_archived_pages); this one counts whichever pages are.
    assert blogposts | current <= set(ids) <= blogposts | pages, sorted(set(ids) ^ (blogposts | current))[:10]
    await org.index(connector, kinds=kinds, skip=pages - current)
    # A query that names no content state leaves out the records stored as archived. Until that state is written
    # (CONTENT_STATE_WRITE), a stored archived page is not known as archived and is counted.
    from app.models import content_state

    archived_counted = set() if content_state.CONTENT_STATE_WRITE else pages - current
    apps = [connector.connector_id]

    await _ask_and_check(org, JIRA_SA, apps, [{"field": "record_type", "in": ["CONFLUENCE_BLOGPOST"]}],
                         want={ids[e] for e in blogposts}, marked={ids[e] for e in marked_ext & blogposts},
                         label="blog posts")
    await _ask_and_check(org, JIRA_SA, apps, [{"field": "record_type", "in": ["CONFLUENCE_PAGE"]}],
                         want={ids[e] for e in current | (archived_counted & set(ids))},
                         marked={ids[e] for e in marked_ext & pages},
                         label="pages")


# ---- Notion ----------------------------------------------------------------------------------------------------

NOTION_TOKEN = "connsim-token"
NOTION_VERSION = "2025-09-03"


async def test_notion_record_type_and_created_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.notion.connector import NotionConnector

    unpaced(monkeypatch, NotionConnector, "notion")
    Router(monkeypatch, lambda h: (h or "").lower() == "api.notion.com").install()
    sim = Sim({"Authorization": f"Bearer {NOTION_TOKEN}", "Notion-Version": NOTION_VERSION, "Host": "api.notion.com"})
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")

    async def search(kind: str) -> list[dict[str, Any]]:
        out, cursor = [], None
        while True:
            page = await sim.call("POST", "/v1/search", {"filter": {"property": "object", "value": kind}, "page_size": 100,
                                                         **({"start_cursor": cursor} if cursor else {})})
            out += page["results"]
            if not page.get("has_more"):
                return out
            cursor = page["next_cursor"]

    users = (await sim.call("GET", "/v1/users?page_size=100"))["results"]
    await org.setup([(u["person"]["email"], u.get("name") or "") for u in users
                     if u.get("type") == "person" and (u.get("person") or {}).get("email")])
    asker = next(iter(org.user_key))
    parent = next(p for p in await search("page") if (p.get("parent") or {}).get("type") in ("workspace", "teamspace"))
    seeded = [True, True, False]
    made = []
    for n, phrase in enumerate(seeded):
        text = f"Seen near the dock: {PHRASE}." if phrase else "Nothing of note."
        out = await sim.call("POST", "/v1/pages", {
            "parent": {"page_id": parent["id"]},
            "properties": {"title": {"title": [{"text": {"content": f"Joint page {n}"}}]}},
            "children": [{"object": "block", "type": "paragraph",
                          "paragraph": {"rich_text": [{"type": "text", "text": {"content": text}}]}}]})
        made.append(str(out["id"]))
    today = _today()
    # What Notion serves as created today: the seeded pages, and any the simulated workspace made today.
    fresh = {str(p["id"]) for p in await search("page") if p["created_time"][:10] >= today}
    assert set(made) <= fresh

    connector = await org.add_connector(NotionConnector, Connectors.NOTION.value, "Notion",
                                        auth={"authType": "API_TOKEN", "apiToken": NOTION_TOKEN})
    await sim.call("POST", "/_sim/calls/reset")
    await org.full_sync(connector)
    calls = await sim.call("GET", "/_sim/calls")
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "WEBPAGE"]
    # What one full sync costs at the source, for the run's output (pytest -rA): requests by endpoint, per record.
    kinds: dict[str, int] = {}
    for d in await org.records(connector.connector_id):
        kinds[str(d.get("recordType"))] = kinds.get(str(d.get("recordType")), 0) + 1
    top = sorted(calls["endpoints"].items(), key=lambda kv: -kv[1]["count"])
    print(f"notion.sync_cost total={calls['total']} records={kinds} "
          f"per_webpage={calls['total'] / max(len(docs), 1):.1f}")
    for key, v in top:
        print(f"notion.sync_cost.endpoint {key} count={v['count']} statuses={v['by_status']}")
    ids = _by_external(docs)
    assert fresh <= set(ids), sorted(fresh - set(ids))
    await org.index(connector, kinds={"WEBPAGE"})
    apps = [connector.connector_id]
    marked = {ids[e] for e, phrase in zip(made, seeded, strict=True) if phrase}
    await _ask_and_check(org, asker, apps, [{"field": "record_type", "in": ["WEBPAGE"]},
                                            {"field": "created", "from": today}],
                         want={ids[e] for e in fresh}, marked=marked, label="pages made today")


def _today() -> str:
    import datetime as dt

    return dt.datetime.now(dt.UTC).date().isoformat()


# ---- Zendesk ---------------------------------------------------------------------------------------------------

ZENDESK_SUFFIXES = (".zendesk.com", ".zdusercontent.com", ".zendeskusercontent.com")
ZENDESK_OAUTH = {"client_id": "pipeshub-client", "client_secret": "pipeshub-secret", "access_token": "zd-sim-access-1",
                 "refresh_token": "zd-sim-refresh-1", "user": "admin", "scope": "read",
                 "redirect_uri": "http://localhost:3001/connectors/oauth/callback/Zendesk"}


async def test_zendesk_priority_and_status_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.zendesk.connector import ZendeskConnector

    Router(monkeypatch, lambda h: (h or "").lower().endswith(ZENDESK_SUFFIXES)).install()
    sim = Sim()
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("DELETE", "/_sim/zendesk/behaviours")
    # (status, priority, phrase) per ticket, in an account of the test's own.
    seeded = [("open", "high", True), ("open", "high", True), ("pending", "high", False), ("open", "low", True),
              ("solved", "normal", False)]
    await sim.call("PUT", "/_sim/zendesk/scenario", {
        "subdomain": "jointsim", "seed": 3, "clock": "real", "oauth": dict(ZENDESK_OAUTH),
        "groups": [{"key": "support", "name": "Support", "default": True}],
        "organizations": [{"key": "org", "name": "Org", "shared_tickets": True}],
        "users": [{"key": "admin", "name": "Admin", "email": "admin@corp.example", "role": "admin", "groups": ["support"]},
                  {"key": "alice", "name": "Alice", "email": "alice@customer.example", "organization": "org"}],
        "tickets": [{"key": f"t{n}", "subject": f"Joint ticket {n}", "requester": "alice", "group": "support",
                     "status": status, "priority": priority,
                     "description": f"Seen near the dock: {PHRASE}." if phrase else "Nothing of note."}
                    for n, (status, priority, phrase) in enumerate(seeded)]})
    api = {"Host": "jointsim.zendesk.com", "Authorization": f"Bearer {ZENDESK_OAUTH['access_token']}"}
    served = (await sim.call("GET", "/api/v2/tickets.json?per_page=100", headers=api))["tickets"]
    assert len(served) == len(seeded), [t["subject"] for t in served]
    number = {str(t["id"]): int(t["subject"].rsplit(" ", 1)[1]) for t in served}
    high = {e for e, t in zip(number, served, strict=True) if t["priority"] == "high"}
    open_ = {str(t["id"]) for t in served if t["status"] == "open"}
    marked_ext = {e for e, n in number.items() if seeded[n][2]}
    await org.setup([("admin@corp.example", "Admin"), ("alice@customer.example", "Alice")])

    connector = await org.add_connector(
        ZendeskConnector, Connectors.ZENDESK.value, "Zendesk",
        auth={"authType": "OAUTH", "subdomain": "jointsim", "clientId": ZENDESK_OAUTH["client_id"],
              "clientSecret": ZENDESK_OAUTH["client_secret"], "redirectUri": ZENDESK_OAUTH["redirect_uri"]},
        credentials={"access_token": ZENDESK_OAUTH["access_token"], "refresh_token": ZENDESK_OAUTH["refresh_token"]},
        created_by=f"user-{org.user_key['admin@corp.example']}")
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "TICKET"]
    ids = _by_external(docs)
    assert set(ids) == set(number), (sorted(ids), sorted(number))
    await org.index(connector, kinds={"TICKET"})
    apps, asker = [connector.connector_id], "admin@corp.example"

    await _ask_and_check(org, asker, apps, [{"field": "priority", "in": ["HIGH"]}], want={ids[e] for e in high},
                         marked={ids[e] for e in marked_ext & high}, label="priority")
    await _ask_and_check(org, asker, apps, [{"field": "priority", "in": ["HIGH"]}, {"field": "source_status", "in": ["open"]}],
                         want={ids[e] for e in high & open_}, marked={ids[e] for e in marked_ext & high & open_},
                         label="priority and status")


# ---- Slack -----------------------------------------------------------------------------------------------------


async def test_slack_channel_type_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    import slack_sdk

    import app.sources.client.slack.slack as slack_client
    from app.connectors.sources.slack.team.connector import SlackConnector

    # The connector builds WebClient(token=...) with Slack's own address and has no setting for another.
    unpaced(monkeypatch, SlackConnector, "slack")
    monkeypatch.setattr(slack_client, "WebClient", lambda **kw: slack_sdk.WebClient(base_url=SIM + "/api/", **kw))
    Router(monkeypatch, lambda h: (h or "").lower().endswith("slack.com")).install()
    sim = Sim()
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    expected = await sim.call("GET", "/_sim/slack/expected?messages=false")
    bot = (await sim.call("GET", "/_sim/slack/tokens"))["bot"]
    users = expected["users"]
    await org.setup([(u["email"], uid) for uid, u in users.items() if u.get("email") and u["active"]])
    readable = set(expected["bot"]["channels"])

    def pick(kind: str) -> str:
        return next(c for c, ch in sorted(expected["channels"].items()) if ch["type"] == kind and c in readable
                    and not ch["archived"] and not ch["ext_shared"]
                    and any(users.get(m, {}).get("active") and users[m].get("email") for m in ch["members"]))

    public, private = pick("public_channel"), pick("private_channel")
    author = {c: next(m for m in expected["channels"][c]["members"] if users.get(m, {}).get("active")
                      and users[m].get("email")) for c in (public, private)}
    async def read_all(method: str, form: dict[str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page = await sim.call("POST", f"/api/{method}", headers={"Authorization": f"Bearer {bot}"},
                                  form={**form, "limit": "200", **({"cursor": cursor} if cursor else {})})
            out += page["messages"]
            cursor = (page.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return out

    async def served(channel: str) -> list[dict[str, Any]]:
        top = await read_all("conversations.history", {"channel": channel})
        replies = [r for m in top if m.get("reply_count")
                   for r in await read_all("conversations.replies", {"channel": channel, "ts": m["ts"]})
                   if r["ts"] != m["ts"]]
        return top + replies

    # The two channels are emptied first, so what they hold is exactly what is seeded here: the expected records
    # come from the seeds alone, whatever the generated history held (markup, bot posts, threads).
    for channel in (public, private):
        old = await served(channel)
        if old:
            # Replies before their parent: a parent deleted while it has replies stays as a placeholder.
            await sim.call("POST", "/_sim/slack/ops", [{"op": "delete", "channel": channel, "ts": m["ts"]}
                                                       for m in reversed(old)])
        assert not await served(channel), channel
    # (channel, phrase): two phrase posts in the public channel, one in the private one, one plain post in each.
    # Each text is its own, so every seeded message can be found in the record that holds it.
    seeded = [(public, True), (public, True), (public, False), (private, True), (private, False)]
    texts = [(c, f"Post {n}. Seen near the dock: {PHRASE}." if phrase else f"Post {n}. Nothing of note.")
             for n, (c, phrase) in enumerate(seeded)]
    await sim.call("POST", "/_sim/slack/ops", [{"op": "post", "channel": c, "user": author[c], "text": t}
                                               for c, t in texts])
    for channel in (public, private):
        assert sorted(m["text"] for m in await served(channel)) == sorted(t for c, t in texts if c == channel)

    connector = await org.add_connector(
        SlackConnector, Connectors.SLACK.value, "Slack", auth={"authType": "API_TOKEN", "apiToken": bot},
        sync={"channel_ids": {"operator": "in", "type": "list", "value": [public, private]}})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "MESSAGE"]
    await org.index(connector, kinds={"MESSAGE"})
    # Messages a few minutes apart are stored as one record, so a record is found by the text it streamed, never by
    # a message's ts. The stream is JSON, so a message is looked for as JSON writes it.
    text_of = {org.text.owner[v]: t for v, t in org.text.text.items()}
    records = {d["id"] for d in docs}
    holding: dict[str, set[str]] = {}
    for _, t in texts:
        found = {r for r in records if json.dumps(t, ensure_ascii=False)[1:-1] in text_of.get(r, "")}
        assert len(found) == 1, (t, len(found))
        holding[t] = found
    # Every record is one of the seeds' records: none is missing, none is left over.
    by_channel = {c: set().union(*(holding[t] for cc, t in texts if cc == c)) for c in (public, private)}
    assert records == by_channel[public] | by_channel[private], len(records)
    assert not by_channel[public] & by_channel[private]
    holders = set().union(*(holding[t] for _, t in texts if PHRASE in t))
    asker = users[author[public]]["email"]
    # The asker reads the private channel too only when a member of it.
    apps = [connector.connector_id]
    await _ask_and_check(org, asker, apps, [{"field": "channel_type", "in": ["PUBLIC"]}],
                         want=by_channel[public], marked=holders & by_channel[public], label="public channel")
    private_asker = users[author[private]]["email"]
    await _ask_and_check(org, private_asker, apps, [{"field": "channel_type", "in": ["PRIVATE"]}],
                         want=by_channel[private], marked=holders & by_channel[private],
                         label="private channel")


# ---- Box -------------------------------------------------------------------------------------------------------

BOX_HOSTS = {"api.box.com", "upload.box.com", "dl.boxcloud.com", "public.boxcloud.com", "account.box.com"}
BOX_CLIENT = {"client_id": "box-client", "client_secret": "box-secret"}
BOX_ENTERPRISE = "9000001"


async def test_box_extension_and_size_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.box.connector import BoxConnector

    Router(monkeypatch, lambda h: (h or "").lower() in BOX_HOSTS).install()
    sim = Sim()
    await sim.call("DELETE", "/_sim/faults")
    # An enterprise of the test's own: one folder of alice's, with files of known extensions and sizes.
    await sim.call("PUT", "/_sim/box/scenario", {
        "seed": 11, "enterprise": {"id": BOX_ENTERPRISE, "name": "Simcorp"}, "oauth": dict(BOX_CLIENT),
        "users": [{"key": k, "name": k.title(), "login": f"{k}@simcorp.example"} for k in ("alice", "bob")],
        "items": [{"key": "joint", "type": "folder", "owner": "alice", "name": "Joint"},
                  {"key": "notes", "parent": "joint", "name": "notes.md", "size": 500},
                  {"key": "report", "parent": "joint", "name": "report.pdf", "size": 4000},
                  {"key": "plain", "parent": "joint", "name": "plain.txt", "size": 300}]})
    expected = await sim.call("GET", "/_sim/box/expected?items=1")
    alice = next(u for u in expected["users"] if u["login"] == "alice@simcorp.example")
    folder = next(i for i in expected["items"] if i["type"] == "folder" and i["name"] == "Joint")
    token = (await sim.call("POST", "/oauth2/token", headers={"Host": "api.box.com"}, form={
        **BOX_CLIENT, "grant_type": "client_credentials", "box_subject_type": "user",
        "box_subject_id": alice["id"]}))["access_token"]
    uploaded: dict[str, bool] = {}
    for n, phrase in enumerate((True, True, False)):
        text = f"Seen near the dock: {PHRASE}.\n" if phrase else "Nothing of note.\n"
        r = await sim.http.post("/api/2.0/files/content", headers={"Host": "upload.box.com",
                                                                   "Authorization": f"Bearer {token}"},
                                files={"attributes": (None, json.dumps({"name": f"joint-{n}.txt",
                                                                        "parent": {"id": folder["id"]}})),
                                       "file": (f"joint-{n}.txt", text.encode(), "text/plain")})
        assert r.status_code == 201, r.text[:300]
        uploaded[str(r.json()["entries"][0]["id"])] = phrase
    files = {str(i["id"]): i for i in (await sim.call("GET", "/_sim/box/expected?items=1"))["items"]
             if i["type"] == "file" and not i["trashed"]}
    txt = {e for e, i in files.items() if i["name"].endswith(".txt")}
    big = {e for e, i in files.items() if i["size"] >= 1000}
    marked_ext = {e for e, phrase in uploaded.items() if phrase}
    await org.setup([(u["login"], u["name"]) for u in expected["users"] if u["status"] == "active"])

    connector = await org.add_connector(
        BoxConnector, Connectors.BOX.value, "Box",
        auth={"authType": "API_TOKEN", "clientId": BOX_CLIENT["client_id"], "clientSecret": BOX_CLIENT["client_secret"],
              "enterpriseId": BOX_ENTERPRISE})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "FILE"]
    ids = _by_external(docs)
    assert set(files) <= set(ids), (sorted(set(files) - set(ids)), sorted(ids))
    await org.index(connector, kinds={"FILE"})
    apps, asker = [connector.connector_id], alice["login"]
    await _ask_and_check(org, asker, apps, [{"field": "extension", "in": ["txt"]}], want={ids[e] for e in txt},
                         marked={ids[e] for e in marked_ext}, label="extension")
    await _ask_and_check(org, asker, apps, [{"field": "size_bytes", "from": 1000}], want={ids[e] for e in big},
                         marked=set(), label="size")


# ---- Dropbox ---------------------------------------------------------------------------------------------------

DROPBOX_HOSTS = {"api.dropboxapi.com", "content.dropboxapi.com", "notify.dropboxapi.com"}
DROPBOX_APP = {"key": "joint-app-key", "secret": "joint-app-secret"}
DROPBOX_REFRESH = "joint-refresh-token"


async def test_dropbox_extension_and_size_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.dropbox.connector import DropboxConnector

    Router(monkeypatch, lambda h: (h or "").lower() in DROPBOX_HOSTS
           or (h or "").lower().endswith(".dl.dropboxusercontent.com")).install()
    sim = Sim()
    scopes = list(DropboxConnector._connector_metadata["config"]["auth"]["oauthConfigs"]["OAUTH"]["scopes"])
    phrase_text, plain_text = f"Seen near the dock: {PHRASE}.\n", "Nothing of note.\n"
    # (key, name, text or size): a team of the test's own, every file in alice's home folder.
    files = [("j0", "joint-0.txt", phrase_text), ("j1", "joint-1.txt", phrase_text), ("j2", "joint-2.txt", plain_text),
             ("notes", "notes.md", plain_text), ("big", "big.pdf", 5000)]
    await sim.call("DELETE", "/_sim/dropbox/faults")
    await sim.call("DELETE", "/_sim/dropbox/behaviours")
    await sim.call("PUT", "/_sim/dropbox/scenario", {
        "seed": 5, "kind": "team", "app": dict(DROPBOX_APP),
        "oauth": {"refresh_token": DROPBOX_REFRESH, "kind": "team", "member": "alice", "scopes": scopes},
        "members": [{"key": "alice", "name": "Alice Admin", "role": "team_admin"}, {"key": "bob", "name": "Bob Builder"}],
        "items": [{"key": k, "in": "home:alice", "name": n,
                   **({"text": v, "size": len(v.encode())} if isinstance(v, str) else {"size": v})} for k, n, v in files]})
    expected = await sim.call("GET", "/_sim/dropbox/expected")
    key_id = {k: str(expected["keys"][k]) for k, _, _ in files}
    txt = {key_id[k] for k, n, _ in files if n.endswith(".txt")}
    big = {key_id[k] for k, _, v in files if not isinstance(v, str) and v >= 1000}
    marked_ext = {key_id[k] for k, _, v in files if v == phrase_text}
    members = [m for m in expected["members"] if m["status"] != "removed"]
    await org.setup([(m["email"], m["name"]) for m in members])
    alice = next(m["email"] for m in members if m["key"] == "alice")
    await org.config.set_config("/services/oauth/dropbox", [{
        "_id": "oauth-joint", "config": {"clientId": DROPBOX_APP["key"], "clientSecret": DROPBOX_APP["secret"]},
        "oauthInstanceName": "Joint OAuth app"}])

    connector = await org.add_connector(
        DropboxConnector, Connectors.DROPBOX.value, "Cloud Storage",
        auth={"oauthConfigId": "oauth-joint", "connectorScope": "team", "connectorType": "Dropbox", "authType": "OAUTH"},
        credentials={"access_token": "", "refresh_token": DROPBOX_REFRESH, "token_type": "bearer", "isTeam": True},
        created_by=f"user-{org.user_key[alice.lower()]}")
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "FILE"]
    ids = _by_external(docs)
    assert set(key_id.values()) <= set(ids), (sorted(key_id.values()), sorted(ids))
    await org.index(connector, kinds={"FILE"})
    apps = [connector.connector_id]
    await _ask_and_check(org, alice, apps, [{"field": "extension", "in": ["txt"]}], want={ids[e] for e in txt},
                         marked={ids[e] for e in marked_ext}, label="extension")
    await _ask_and_check(org, alice, apps, [{"field": "size_bytes", "from": 1000}], want={ids[e] for e in big},
                         marked=set(), label="size")


async def test_confluence_first_sync_holds_archived_pages(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page archived before the first sync is stored, streams its content, and is found by filter and text."""
    from app.connectors.sources.atlassian.confluence_cloud.connector import (
        ConfluenceConnector,
    )
    from app.models import content_state

    Router(monkeypatch, _atlassian).install()
    basic = "Basic " + base64.b64encode(f"{JIRA_SA}:sim-token".encode()).decode()
    sim = Sim({"Authorization": basic})
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("POST", "/_sim/reset")
    people = [p for p in await sim.call("GET", "/_sim/users?detail=true") if p["email"] and p["account_type"] != "app"]
    await org.setup([(p["email"], p["display_name"]) for p in people] + [(JIRA_SA, "Sync")])

    async def listing(path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while path:
            page = await sim.call("GET", path)
            out += page["results"]
            path = (page.get("_links") or {}).get("next") or ""
        return out

    # An archived space's pages are still current, so the archived pages asked about are in a current space.
    space = next(s for s in await listing("/wiki/api/v2/spaces?limit=250")
                 if s.get("type") != "personal" and s.get("status") == "current")
    # (archive it, phrase): the phrase is in one archived page and one current page; one archived page lacks it.
    seeded = [(True, True), (False, True), (True, False)]
    made: list[str] = []
    for n, (_, phrase) in enumerate(seeded):
        body = f"<p>Filed away near the dock: {PHRASE}.</p>" if phrase else "<p>Nothing of note.</p>"
        out = await sim.call("POST", "/wiki/api/v2/pages", {
            "spaceId": space["id"], "status": "current", "title": f"Joint archived {n} {uuid.uuid4().hex[:6]}",
            "body": {"representation": "storage", "value": body}})
        made.append(str(out["id"]))
    to_archive = [i for i, (archive, _) in zip(made, seeded, strict=True) if archive]
    await sim.call("POST", "/wiki/rest/api/content/archive", {"pages": [{"id": i} for i in to_archive]})
    marked_ext = {i for i, (_, phrase) in zip(made, seeded, strict=True) if phrase}
    archived = {str(p["id"]) for p in await listing(f"/wiki/api/v2/spaces/{space['id']}/pages?limit=250&status=archived")}
    pages = {str(p["id"]) for p in await listing(f"/wiki/api/v2/spaces/{space['id']}/pages?limit=250")}
    assert set(to_archive) <= archived <= pages, (sorted(to_archive), sorted(archived)[:10])

    connector = await org.add_connector(
        ConfluenceConnector, Connectors.CONFLUENCE.value, "Atlassian",
        auth={"authType": "API_TOKEN", "baseUrl": ATLASSIAN_SITE, "email": JIRA_SA, "apiToken": "sim-token"},
        sync={"space_keys": {"operator": "in", "type": "list", "value": [space["key"]]}})
    await org.full_sync(connector)
    ids = _by_external([d for d in await org.records(connector.connector_id)
                        if d.get("recordType") == "CONFLUENCE_PAGE"])
    assert archived <= set(ids), ("archived pages not stored", sorted(archived - set(ids))[:10])
    assert set(ids) == pages, sorted(set(ids) ^ pages)[:10]

    # Every page streams, the archived ones too: a read by id that named only the current status would not find them.
    streamed = await org.index(connector, kinds={"CONFLUENCE_PAGE"})
    assert archived <= set(streamed.values()), ("archived pages not streamed", sorted(archived - set(streamed.values())))
    text = {org.text.owner[v]: t for v, t in org.text.text.items()}
    archived_marked = ids[to_archive[0]]
    assert PHRASE in text[archived_marked], text[archived_marked][:300]

    # No content state is stored yet (CONTENT_STATE_WRITE off), so a query that names none counts archived pages;
    # once it is stored, the query names both states to count them.
    where: list[dict[str, Any]] = [{"field": "record_type", "in": ["CONFLUENCE_PAGE"]}]
    if content_state.CONTENT_STATE_WRITE:
        where.append({"field": "content_state", "in": ["current", "archived"]})
    await _ask_and_check(org, JIRA_SA, [connector.connector_id], where, want={ids[e] for e in pages},
                         marked={ids[e] for e in marked_ext}, label="archived pages")


# ---- Google Drive ----------------------------------------------------------------------------------------------

GOOGLE_KEY = json.dumps({"type": "service_account", "client_email": "sync@joint-sim.iam.example", "private_key": "x"})


async def test_drive_extension_filter_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.google.drive.team.connector import (
        GoogleDriveTeamConnector,
    )

    point_google_at(monkeypatch, SIM)
    sim = Sim()
    await sim.call("DELETE", "/_sim/faults")
    people = [p for p in await sim.call("GET", "/_sim/google/users") if p["active"]]
    admin = next(p["email"] for p in people if p["is_admin"])
    owner = next(p["email"] for p in people if not p["is_admin"])
    await org.setup([(p["email"], p["display_name"]) for p in people])

    def as_owner(extra: dict[str, str] | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer sim:{owner}", **(extra or {})}

    # A folder of the owner's own, which the connector is scoped to, holding files of known extensions.
    folder = await sim.call("POST", "/drive/v3/files", {"name": f"Joint {uuid.uuid4().hex[:6]}", "parents": ["root"],
                                                        "mimeType": "application/vnd.google-apps.folder"},
                            headers=as_owner())
    phrase_text, plain_text = f"Seen near the dock: {PHRASE}.\n", "Nothing of note.\n"
    seeded = [("joint-0.txt", phrase_text), ("joint-1.txt", phrase_text), ("joint-2.txt", plain_text),
              ("notes.md", plain_text)]
    made: dict[str, str] = {}
    for name, text in seeded:
        mime = "text/markdown" if name.endswith(".md") else "text/plain"
        meta = json.dumps({"name": name, "parents": [folder["id"]], "mimeType": mime})
        body = (f"--joint\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{meta}\r\n"
                f"--joint\r\nContent-Type: {mime}\r\n\r\n{text}\r\n--joint--\r\n").encode()
        r = await sim.http.post("/upload/drive/v3/files?uploadType=multipart", content=body,
                                headers=as_owner({"Content-Type": "multipart/related; boundary=joint"}))
        assert r.status_code == 200, r.text[:300]
        made[str(r.json()["id"])] = name
    txt = {i for i, n in made.items() if n.endswith(".txt")}
    md = {i for i, n in made.items() if n.endswith(".md")}
    marked_ext = {i for i, (_, text) in zip(made, seeded, strict=True) if text == phrase_text}

    connector = await org.add_connector(
        GoogleDriveTeamConnector, Connectors.GOOGLE_DRIVE_WORKSPACE.value, "Google Workspace",
        auth={"adminEmail": admin, "connectorScope": "team", "serviceAccountJson": GOOGLE_KEY},
        sync={"folder_ids": {"operator": "in", "type": "list", "value": [folder["id"]]}})
    await org.full_sync(connector)
    # The folder is a FILE record too; isFile, which tells it apart, is stored with the file's own fields.
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "FILE"]
    ids = _by_external(docs)
    assert set(ids) == set(made) | {folder["id"]}, (sorted(made), folder["id"], sorted(ids))
    await org.index(connector, kinds={"FILE"})
    apps = [connector.connector_id]
    await _ask_and_check(org, owner, apps, [{"field": "extension", "in": ["txt"]}], want={ids[e] for e in txt},
                         marked={ids[e] for e in marked_ext}, label="txt")
    await _ask_and_check(org, owner, apps, [{"field": "extension", "in": ["md"]}], want={ids[e] for e in md},
                         marked=set(), label="md")


# ---- Gmail -----------------------------------------------------------------------------------------------------

def _service_account_key() -> tuple[str, str]:
    """A key pair for this run only (private PKCS#8 PEM, public PEM): the simulator checks the sign-in's signature."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return (key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode(),
            key.public_key().public_bytes(serialization.Encoding.PEM,
                                          serialization.PublicFormat.SubjectPublicKeyInfo).decode())


async def test_gmail_record_type_filter_with_text_and_mail_fields_unknown(org: Org,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.google.common.gmail_endpoint import (
        ENV as GMAIL_BASE_ENV,
    )
    from app.connectors.sources.google.gmail.team.connector import (
        GoogleGmailTeamConnector,
    )

    monkeypatch.setenv(GMAIL_BASE_ENV, SIM)
    sim = Sim()
    private, public = _service_account_key()
    account = {"type": "service_account", "project_id": "joint-sim", "private_key_id": "k-joint",
               "private_key": private, "client_email": "sync@joint-sim.iam.gserviceaccount.com",
               "client_id": "108000000000000000002", "token_uri": "https://oauth2.googleapis.com/token"}
    domain = "jointmail.example"
    # (from, to, phrase, attachment): mail between two people of a tenant of the test's own.
    seeded = [("alice", "bob", True, False), ("bob", "alice", True, True), ("alice", "bob", False, True)]
    await sim.call("DELETE", "/_sim/faults")
    await sim.call("DELETE", "/_sim/gmail/behaviours")
    await sim.call("PUT", "/_sim/gmail/scenario", {
        "domain": domain, "app": {"client_email": account["client_email"], "public_key_pem": public},
        "users": [{"key": "admin", "admin": True}, {"key": "alice"}, {"key": "bob"}],
        "mail": [{"key": f"m{n}", "from": f, "to": [t], "subject": f"Joint mail {n}", "days_ago": 1,
                  "body": f"Seen near the dock: {PHRASE}." if phrase else "Nothing of note.",
                  **({"attachments": [{"name": f"a{n}.txt", "mime": "text/plain", "size": 200}]} if att else {})}
                 for n, (f, t, phrase, att) in enumerate(seeded)]})
    alice = f"alice@{domain}"
    await org.setup([(f"{k}@{domain}", k.title()) for k in ("admin", "alice", "bob")])

    connector = await org.add_connector(
        GoogleGmailTeamConnector, Connectors.GOOGLE_MAIL_WORKSPACE.value, "Google Workspace",
        auth={"adminEmail": f"admin@{domain}", "serviceAccountJson": json.dumps(account)})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "MAIL"]
    ids = _by_external(docs)
    await org.index(connector, kinds={"MAIL"})
    expected = await sim.call("GET", "/_sim/gmail/expected")
    # Every copy in alice's mailbox is a mail she can read: the SENT copy of what she wrote, the INBOX copy of
    # what she was sent.
    copies = [c for c in expected["messages"] if c["mailbox"] == alice]
    assert len(copies) == len(seeded), [c["key"] for c in copies]
    mine = {str(c["id"]) for c in copies}
    assert mine <= set(ids), sorted(mine - set(ids))
    marked = {str(c["id"]) for c in copies if seeded[int(str(c["key"])[1:])][2]}
    apps = [connector.connector_id]
    await _ask_and_check(org, alice, apps, [{"field": "record_type", "in": ["MAIL"]}], want={ids[e] for e in mine},
                         marked={ids[e] for e in marked}, label="mail")
    # Gmail's records answer no mail field yet: every one of alice's mails is unknown for it, none is a match.
    result, _ = await org.ask(alice, apps, {"where": [{"field": "has_attachment", "in": ["TRUE"]}]})
    assert result.total == 0 and sum(result.unknown.values()) == len(mine), (result.total, result.unknown)


# ---- Outlook ---------------------------------------------------------------------------------------------------

GRAPH_DIRECTORY = "00000000-0000-0000-0000-00000000c1c1"


async def test_outlook_mail_fields_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared mail fields Outlook writes, each asked once, against what the simulator serves: the expected
    records are read from each mailbox as Graph lists it, so the generated mail counts as well as the seeded."""
    import azure.identity.aio as azure_aio
    from azure.core.credentials import AccessToken

    import app.sources.client.microsoft.microsoft as microsoft_client
    from app.connectors.sources.microsoft.common.outlook_folders import (
        IMMUTABLE_ID_TYPE,
    )
    from app.connectors.sources.microsoft.outlook.connector import OutlookConnector

    class Credential:
        """Signs nothing: the simulator takes a bearer that is not a token as the application."""

        def __init__(self, *_: Any, **__: Any) -> None:  # noqa: ANN401
            pass

        async def get_token(self, *_: Any, **__: Any) -> AccessToken:  # noqa: ANN401
            return AccessToken("simulator-token", int(time.time()) + 3600)

        async def close(self) -> None:
            return None

        async def __aenter__(self) -> "Credential":
            return self

        async def __aexit__(self, *_: Any) -> None:  # noqa: ANN401
            return None

    monkeypatch.setattr(azure_aio, "ClientSecretCredential", Credential)
    monkeypatch.setattr(microsoft_client, "ClientSecretCredential", Credential, raising=False)
    Router(monkeypatch, lambda h: (h or "").lower() == "graph.microsoft.com").install()
    sim = Sim({"Host": "graph.microsoft.com", "Authorization": "Bearer simulator-token"})
    await sim.call("DELETE", "/_sim/faults")
    people = [p for p in await sim.call("GET", "/_sim/graph/users") if p["active"] and p["user_type"] != "Guest"]
    alice, bob, carol = people[0], people[1], people[2]
    await org.setup([(p["email"], p["display_name"]) for p in people])
    partner = "joint.partner@outside.example"

    def to(*who: str) -> list[dict[str, Any]]:
        return [{"emailAddress": {"address": a}} for a in who]

    # The simulator keeps what a write sent for its whole life, so the other store's run left its mail there too.
    tag = f"Joint mail {uuid.uuid4().hex[:8]}"
    phrase_body, plain_body = f"Seen near the dock: {PHRASE}.", "Nothing of note."
    note = {"@odata.type": "#microsoft.graph.fileAttachment", "name": "joint-notes.txt", "contentType": "text/plain",
            "contentBytes": base64.b64encode(b"notes").decode()}
    # Sent as alice, as Graph takes a mail to send (https://learn.microsoft.com/en-us/graph/api/user-sendmail, 202;
    # a copy is saved to Sent Items by default), and one draft left in her Drafts.
    sends = [({"subject": f"{tag} 0", "toRecipients": to(bob["email"]), "attachments": [note]}, phrase_body),
             ({"subject": f"{tag} 1", "toRecipients": to(bob["email"]), "ccRecipients": to(carol["email"])},
              phrase_body),
             ({"subject": f"{tag} 2", "toRecipients": to(carol["email"], partner)}, plain_body)]
    for message, body in sends:
        await sim.call("POST", f"/v1.0/users/{alice['oid']}/sendMail", {
            "message": {**message, "body": {"contentType": "Text", "content": body}}}, ok=(202,))
    await sim.call("POST", f"/v1.0/users/{alice['oid']}/messages", {
        "subject": f"{tag} draft", "toRecipients": to(partner), "body": {"contentType": "Text", "content": phrase_body}},
        ok=(201,))

    # The id type the connector stores (outlook_folders.prefer_immutable_ids), so served ids match stored ones.
    immutable = {"Prefer": f'IdType="{IMMUTABLE_ID_TYPE}"'}

    async def pages(path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        while path:
            page = await sim.call("GET", path, headers=immutable)
            out += page["value"]
            path = (page.get("@odata.nextLink") or "").replace("https://graph.microsoft.com", "")
        return out

    async def mailbox(person: dict[str, Any]) -> list[dict[str, Any]]:
        """The mail the connector syncs by default, read folder by folder as it walks them: the folder tree listed
        without includeHiddenFolders, so no hidden folder or any below one, and without Deleted Items and what is
        below it (OutlookFolders.DEFAULT_EXCLUDED)."""
        user = f"/v1.0/users/{person['oid']}"
        deleted = (await sim.call("GET", f"{user}/mailFolders/deleteditems", headers=immutable))["id"]
        folders = [f["id"] for f in await pages(f"{user}/mailFolders?$top=100") if f["id"] != deleted]
        for folder in folders:
            folders += [c["id"] for c in await pages(f"{user}/mailFolders/{folder}/childFolders?$top=100")]
        served: list[dict[str, Any]] = []
        for folder in folders:
            served += await pages(f"{user}/mailFolders/{folder}/messages?$top=1000&$select=id,subject,from,"
                                  "toRecipients,ccRecipients,hasAttachments,isDraft,body")
        return list({m["id"]: m for m in served}.values())

    connector = await org.add_connector(
        OutlookConnector, Connectors.OUTLOOK.value, "Microsoft",
        auth={"tenantId": GRAPH_DIRECTORY, "clientId": "simulator-client", "clientSecret": "simulator-secret"})
    await org.full_sync(connector)
    docs = [d for d in await org.records(connector.connector_id) if d.get("recordType") == "MAIL"]
    ids = _by_external(docs)
    boxes = {p["email"]: await mailbox(p) for p in (alice, bob, carol)}
    for email, served in boxes.items():
        missing = {m["id"] for m in served} - set(ids)
        assert not missing, (email, len(missing), sorted(missing)[:3])
    joint = {m["id"] for served in boxes.values() for m in served if str(m.get("subject", "")).startswith(tag)}
    assert len(joint) == 3 + 2 + 2 + 1, len(joint)  # alice's 3 sent and 1 draft, bob's 2, carol's 2
    await org.index(connector, kinds={"MAIL"}, skip=set(ids) - joint)
    apps = [connector.connector_id]

    def addr(r: dict[str, Any]) -> str:
        return str(r["emailAddress"]["address"]).lower()

    def phrased(served: list[dict[str, Any]]) -> set[str]:
        return {m["id"] for m in served if m["id"] in joint and PHRASE in str((m.get("body") or {}).get("content"))}

    async def check(asker: dict[str, Any], where: list[dict[str, Any]], pick: Any, label: str) -> None:  # noqa: ANN401
        served = boxes[asker["email"]]
        want = {m["id"] for m in served if pick(m)}
        result, outcome = await org.ask(asker["email"], apps, {"where": where,
                                                               "text": {"about": PHRASE, "phrases": [PHRASE]}})
        matched = {str(i) for i in result.matched_ids}
        expected = {ids[e] for e in want}
        if exact(result):
            assert matched == expected, (label, len(matched), len(expected))
        else:
            # The engine says "at least": every mail that holds the value is among the matches.
            assert expected <= matched, (label, len(expected - matched), result.unknown, result.not_exact)
        marked = {ids[e] for e in phrased(served) & want}
        assert set(outcome.ranked[:len(marked)]) == marked, (label, outcome.ranked[:5], sorted(marked))

    await check(bob, [{"field": "sender_address", "in": [alice["email"].lower()]}],
                lambda m: addr(m["from"]) == alice["email"].lower(), "sender address")
    await check(bob, [{"field": "has_attachment", "in": ["TRUE"]}], lambda m: m["hasAttachments"], "attachment")
    await check(carol, [{"field": "recipient_address", "in": [carol["email"].lower()]}],
                lambda m: carol["email"].lower() in {addr(r) for r in m["toRecipients"] + m["ccRecipients"]},
                "recipient address")
    await check(alice, [{"field": "recipient_domain", "in": ["outside.example"]}],
                lambda m: "outside.example" in {addr(r).rsplit("@", 1)[-1] for r in m["toRecipients"] + m["ccRecipients"]},
                "recipient domain")
    await check(alice, [{"field": "content_state", "in": ["draft"]}], lambda m: m["isDraft"], "draft")
