"""A pull request's draft flag and requested teams end to end: the GitHub Teams connector syncs from the connectors
simulator into a real graph store, and the record query answers ``draft`` and ``requested_team`` from what it stored.
The simulator's pull request listing (GitHub's REST schema) is the truth; the connector makes no call for them beyond
that listing.

Only the configuration store (in memory), the broker and notifications are stand-ins.

Needs a simulator serving GitHub with ``requested_teams`` on the pull request listing (CONNSIM_URL) and a store:

  rtest-remote.sh --stores neo4j,postgres --sim <ref> --sim-serve github \\
    oss <branch> <label> -- tests/integration/graph_db/test_github_pull_request_fields_simulator.py -m integration
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import (
    _begin_full_sync_run,
    _unlink_what_full_sync_missed,
)
from app.core import org_context
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.evaluate import tally
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import Pushdown
from tests.integration.connector_sim.harness import SIM, Org, Router, bounded, sim_url
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]

logger = logging.getLogger("github-pr-fields-sim")
HOSTS = {"api.github.com", "github.com", "private-user-images.githubusercontent.com"}
SYNC_LOGIN = "pipeshub-sync"
RUN_S = 900


@pytest.fixture(params=["neo4j", "postgres"])
async def org(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    if not sim_url("github"):
        pytest.skip("set CONNSIM_URL to a simulator serving github (rtest-remote.sh --sim <ref> --sim-serve github)")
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
            org_id = f"org-ghpr-{uuid.uuid4().hex[:10]}"

            async def wipe() -> None:
                await provider.client.execute_query(
                    "MATCH (n) WHERE n.orgId = $org OR (n:Organization AND n.id = $org) DETACH DELETE n",
                    parameters={"org": org_id})
            stack.push_async_callback(wipe)
        with org_context.for_org(org_id, job="github-pr-fields-sim"):
            yield Org(provider, org_id, logger)


async def test_the_team_connector_stores_each_pull_requests_draft_flag_and_requested_teams(
        org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    await _draft_and_teams(org, monkeypatch, review=False)


async def test_the_team_connector_stores_each_pull_requests_review_decision_and_the_issues_it_closes(
        org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """One GraphQL call per page of pull requests: the decision is stored with its read time, and the issue the
    pull request closes is joined to it by a CLOSES link that ``linked_to`` finds."""
    await _draft_and_teams(org, monkeypatch, review=True)


async def _draft_and_teams(org: Org, monkeypatch: pytest.MonkeyPatch, *, review: bool) -> None:
    token = f"ghp_sim_{SYNC_LOGIN}"
    api = {"Host": "api.github.com", "Authorization": f"token {token}"}
    http = httpx.AsyncClient(base_url=SIM, timeout=600)

    async def call(method: str, path: str, body: Any = None, *, as_api: bool = False) -> httpx.Response:  # noqa: ANN401
        r = await http.request(method, path, json=body, headers=api if as_api else None)
        assert r.status_code < 400, f"simulator {method} {path}: {r.status_code} {r.text[:300]}"
        return r

    Router(monkeypatch, lambda h: (h or "").lower() in HOSTS).install()
    monkeypatch.setenv("GITHUB_FULL_SYNC_CONTENT_SOURCE", "api")
    await call("DELETE", "/_sim/faults")
    await call("POST", "/_sim/reset")
    expected = (await call("GET", "/_sim/github/expected?content=0")).json()
    address = {u["login"]: u.get("email") or u.get("corporate_email") for u in expected["users"]}
    await org.setup([(a, login) for login, a in address.items() if a])
    owner = next(o["login"] for o in expected["orgs"])
    name, team = f"pr-fields-{uuid.uuid4().hex[:6]}", f"reviewers-{uuid.uuid4().hex[:6]}"
    await call("POST", "/_sim/github/ops", [
        {"op": "add_repo", "owner": owner, "name": name, "key": name, "visibility": "private",
         "files": {"README.md": "# pull requests\n"}},
        {"op": "add_team", "org": owner, "slug": team, "key": team, "members": [SYNC_LOGIN], "repos": {name: "write"}},
        {"op": "add_issue", "repo": name, "title": "Closed by draft", "key": f"{name}-issue"},
        {"op": "add_pull", "repo": name, "title": "Draft work", "draft": True, "requested_teams": [team],
         "review_decision": "CHANGES_REQUESTED", "closes": [f"{name}-issue"]},
        {"op": "add_pull", "repo": name, "title": "Ready work"},
    ])
    listed = (await call("GET", f"/repos/{owner}/{name}/pulls?state=all&per_page=100", as_api=True)).json()
    truth = {p["title"]: (p["draft"], sorted(t.get("name") or t["slug"] for t in p["requested_teams"])) for p in listed}
    assert truth == {"Draft work": (True, [team]), "Ready work": (False, [])}

    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
    connector = await org.add_connector(
        GitHubTeamsConnector, Connectors.GITHUB_TEAMS.value, "Github", auth={"authType": "API_TOKEN", "token": token},
        sync={"repo_ids": {"operator": "in", "type": "select", "value": [f"{owner}/{name}"]}},
        scope="team", created_by=f"user-{org.user_key[address[SYNC_LOGIN].lower()]}")
    app_id = connector.connector_id
    processor, seen = _begin_full_sync_run(connector, app_id)
    try:
        await bounded("teams full sync", connector.run_sync(), RUN_S)
        await _unlink_what_full_sync_missed(connector, app_id, org.p, org.logger, seen)
    finally:
        with contextlib.suppress(Exception):
            processor.end_full_sync_run(app_id, seen)

    pulls = [d for d in await org.records(app_id) if d.get("recordType") == "PULL_REQUEST"]
    ids = [d["id"] for d in pulls]
    rows = await org.p.get_record_query_rows(org.org, admitted=AdmittedIds.for_system_job(org.org, ids),
                                             pushdown=Pushdown())
    stored = {r["recordName"]: (r["pullRequest"]["isDraft"], sorted(r["pullRequest"]["requestedTeams"] or []))
              for r in rows}
    assert stored == truth

    def found(*where: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
        t = tally(RecordQuery.model_validate({"where": list(where)}), rows)
        return sorted(r["recordName"] for r in t.matched), dict(t.unknown)

    assert found({"field": "draft", "in": ["TRUE"]}) == (["Draft work"], {})
    assert found({"field": "requested_team", "in": [team.upper()]}) == (["Draft work"], {})
    assert found({"field": "requested_team", "missing": True}) == (["Ready work"], {})
    if review:
        (issue,) = [d for d in await org.records(app_id) if d.get("recordType") == "TICKET"]
        assert found({"field": "review_decision", "in": ["CHANGES_REQUESTED"]}) == (["Draft work"], {})
        # Read with none: known none, never unknown.
        assert found({"field": "review_decision", "missing": True}) == (["Ready work"], {})
        assert found({"linked_to": {"ids": [issue["id"]], "relation": "CLOSES"}}) == (["Draft work"], {})
    await http.aclose()
