"""Filter and text, end to end, for each connector: the real connector syncs from the connectors simulator into a real
graph store, indexing is played by streaming each record, and a record query with a field filter and a text part is
answered as it ships. The answer must equal what the simulator serves: an exact count where the engine says the field
is exact, "at least" where it says so, and unknown where the connector does not write the field.

Each case seeds what it asks about through the vendor's own API or the simulator's operations (a few records with
known field values and a phrase no generated text holds), reads the truth back from the simulator as the connector
would, and scopes the connector to it where the connector has a filter for that. The text part runs the engine's text
step over the streamed text (``harness.StreamedText``); no vector store is started.

One simulator per run, since the simulators' paths overlap (``/graphql`` is Linear's and GitHub's); pick its case
with ``-k``:

  rtest-remote.sh --stores neo4j,postgres --sim main --sim-serve jira oss <branch> <label> -- \\
    tests/integration/graph_db/test_joint_connector_simulator.py -m integration -k jira

Served names (``connsim list``): jira, linear, github.
"""
from __future__ import annotations

import base64
import contextlib
import logging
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
    sim_url,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]

logger = logging.getLogger("joint-connector-sim")
# Words no generated text holds, so the phrase's count is the seeded records alone.
PHRASE = "violet harbor kestrel"
LABEL = "joint-sim-flag"
# The simulator each case needs, by the word after ``test_`` in its name.
SERVED = {"jira": "jira", "linear": "linear", "github": "github"}


class Sim:
    """The simulator over HTTP: its control routes, and a vendor route as one account."""

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.http = httpx.AsyncClient(base_url=SIM, timeout=600, headers=headers or {})

    async def call(self, method: str, path: str, body: Any = None, *, headers: dict[str, str] | None = None,  # noqa: ANN401
                   ok: tuple[int, ...] = ()) -> Any:  # noqa: ANN401
        r = await self.http.request(method, path, json=body, headers=headers)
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
    assert (result.total, exact(result)) == (len(want), True), (label, result.total, result.not_exact, result.unknown,
                                                                 result.stopped, sorted(got ^ want)[:10])
    if len(want) <= 50:
        assert got == want, (label, sorted(got - want)[:5], sorted(want - got)[:5])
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
    team_id = done[0]["id"] if isinstance(done, list) else done["done"][0]["id"]
    served = (await gql("query($t: String!) { team(id: $t) { issues(first: 100) { nodes { id title state { name }"
                        " labels { nodes { name } } } } } }", {"t": team_id}))["team"]["issues"]["nodes"]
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
    people = [(u["email"], u.get("login") or u["email"]) for u in expected["users"] if u.get("email")]
    await org.setup(people)
    sync_email = next(u["email"] for u in expected["users"] if u.get("login") == GITHUB_SYNC and u.get("email"))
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
    # The connector keys an issue by its id or its number; either way, one record per served issue.
    number_of = {str(i["number"]): e for e, i in issues.items()}
    ids = {number_of.get(k, k): v for k, v in by_ext.items()}
    assert set(ids) == set(issues), (sorted(by_ext), sorted(issues))
    await org.index(connector, kinds={"TICKET"})
    apps = [connector.connector_id]

    await _ask_and_check(org, sync_email, apps, [{"field": "labels", "in": [LABEL]}], want={ids[e] for e in labelled},
                         marked={ids[e] for e in marked_ext}, label="label")
    await _ask_and_check(org, sync_email, apps, [{"field": "labels", "in": [LABEL]}, {"field": "status", "in": ["OPEN"]}],
                         want={ids[e] for e in labelled & open_}, marked={ids[e] for e in marked_ext & open_},
                         label="label and open")
