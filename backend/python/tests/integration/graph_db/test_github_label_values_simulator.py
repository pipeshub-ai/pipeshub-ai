"""GitHub label values end to end: the personal GitHub connector syncs from the connectors simulator into a real graph
store, and a question on a repository's label key is answered through ``find_records`` with the catalog and coverage
the connector stored. The simulator's own listing is the truth.

Only the configuration store (in memory), the broker (a recorder) and notifications are stand-ins.

- A new install: one full sync writes every issue's label values (the simulator's label ids), the key reads
  ``indexed``, and a question gives one exact total equal to the simulator's count.
- An existing install: a full sync made while the connector wrote no values, then the connector on the writers list
  and an ordinary (not full) run. That run lists the repository from its first issue (the paced re-read), writes every
  value, and the key reaches ``indexed`` with the same exact total. Re-listing those unchanged issues sends no record
  event, so nothing is indexed again.
- At scale (``GITHUB_VALUES_SIM_ISSUES``, 10,000 by default): both paths again, with the time and the simulator calls
  of each run logged (``github.values_sim.run``) for the PR's cost figures.

Needs a simulator serving GitHub with the labels route (CONNSIM_URL) and a store:

  rtest-remote.sh --stores neo4j,postgres --sim <ref> --sim-serve github \\
    oss <branch> <label> -- tests/integration/graph_db/test_github_label_values_simulator.py -m integration
"""
from __future__ import annotations

import contextlib
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import (
    _begin_full_sync_run,
    _unlink_what_full_sync_missed,
)
from app.core import org_context
from app.core.org_context import OrgContext, bind
from app.models import entities
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.definition import Visibility
from app.services.graph_db import attr_rev
from tests.integration.connector_sim.harness import (
    SIM,
    Org,
    Producer,
    Router,
    bounded,
    sim_url,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)
from tests.unit.agents.actions.knowledge_graph.test_record_query_tool import _state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(5400)]

logger = logging.getLogger("github-values-sim")
HOSTS = {"api.github.com", "github.com", "private-user-images.githubusercontent.com"}
SYNC_LOGIN = "pipeshub-sync"
SMALL = 12
AT_SCALE = int(os.environ.get("GITHUB_VALUES_SIM_ISSUES", "10000"))
RUN_S = 3000  # one sync of the large repository on the shared test box
RECORD_EVENTS = ("newRecord", "updateRecord", "reindexRecord")


def _labels_of(n: int) -> list[str]:
    """Issue ``n``'s labels: bug on every second issue, p1 on every third, both on every sixth, none on the rest."""
    return [name for name, every in (("bug", 2), ("p1", 3)) if n % every == 0]


class Recorder(Producer):
    """The broker, keeping each record event the processor sends."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def _keep(self, message: Any) -> None:  # noqa: ANN401
        text = str(message)
        self.events += [e for e in RECORD_EVENTS if f"'{e}'" in text or f'"{e}"' in text]

    async def send_message(self, topic: str, payload: Any, key: str | None = None) -> bool:  # noqa: ANN401
        self._keep(payload)
        return True

    async def send_messages(self, topic: str, messages: list, **_: Any) -> list[bool]:  # noqa: ANN401
        for m in messages:
            self._keep(m)
        return [True] * len(messages)


@pytest.fixture(params=["neo4j", "postgres"])
async def org(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    if not sim_url("github"):
        pytest.skip("set CONNSIM_URL to a simulator serving github (rtest-remote.sh --sim <ref> --sim-serve github)")
    assert entities.writes_claims(Connectors.GITHUB), "the personal GitHub connector is on the writers list"
    assert attr_rev.ATTR_REV_WRITE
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
            org_id = f"org-ghv-{uuid.uuid4().hex[:10]}"

            async def wipe() -> None:
                # In batches: one transaction deleting 10,000 issues and their edges passes the test server's
                # transaction memory limit.
                await provider.client.execute_query(
                    "MATCH (n) WHERE n.orgId = $org OR (n:Organization AND n.id = $org) "
                    "CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 500 ROWS",
                    parameters={"org": org_id})
            stack.push_async_callback(wipe)
        with org_context.for_org(org_id, job="github-values-sim"):
            yield Org(provider, org_id, logger)


class World:
    """One repository of the test's own in the simulator, as the sync account reads it."""

    def __init__(self, org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
        self.org, self.monkeypatch = org, monkeypatch
        self.token = f"ghp_sim_{SYNC_LOGIN}"
        self.api = {"Host": "api.github.com", "Authorization": f"token {self.token}"}
        self.http = httpx.AsyncClient(base_url=SIM, timeout=600)
        self.owner = self.name = self.email = ""
        self.repo_id = 0
        self.truth: dict[int, set[str]] = {}  # issue number -> label ids

    async def call(self, method: str, path: str, body: Any = None, *, api: bool = False) -> httpx.Response:  # noqa: ANN401
        r = await self.http.request(method, path, json=body, headers=self.api if api else None)
        assert r.status_code < 400, f"simulator {method} {path}: {r.status_code} {r.text[:300]}"
        return r

    async def listing(self, path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        url: str | None = path
        while url:
            r = await self.call("GET", url, api=True)
            out += r.json()
            nxt = r.links.get("next", {}).get("url")
            url = nxt[nxt.index("/repos/"):] if nxt else None
        return out

    async def seed(self, issues: int) -> None:
        Router(self.monkeypatch, lambda h: (h or "").lower() in HOSTS).install()
        # The simulator serves no git smart-HTTP; the connector's API path reads the same content.
        self.monkeypatch.setenv("GITHUB_FULL_SYNC_CONTENT_SOURCE", "api")
        await self.call("DELETE", "/_sim/faults")
        await self.call("POST", "/_sim/reset")
        expected = (await self.call("GET", "/_sim/github/expected?content=0")).json()
        address = {u["login"]: u.get("email") or u.get("corporate_email") for u in expected["users"]}
        await self.org.setup([(a, login) for login, a in address.items() if a])
        self.email = address[SYNC_LOGIN]
        self.owner = next(o["login"] for o in expected["orgs"])
        self.name = f"values-sim-{uuid.uuid4().hex[:6]}"
        await self.call("POST", "/_sim/github/ops", [{"op": "add_repo", "owner": self.owner, "name": self.name,
                                                      "key": self.name, "visibility": "private",
                                                      "files": {"README.md": "# values\n"}}])
        for start in range(0, issues, 500):
            await self.call("POST", "/_sim/github/ops", [
                {"op": "add_issue", "repo": self.name, "title": f"Values issue {n}", "labels": _labels_of(n)}
                for n in range(start + 1, min(issues, start + 500) + 1)])
        self.repo_id = int((await self.call("GET", f"/repos/{self.owner}/{self.name}", api=True)).json()["id"])
        ids = {x["name"]: str(x["id"]) for x in await self.listing(f"/repos/{self.owner}/{self.name}/labels?per_page=100")}
        served = [i for i in await self.listing(f"/repos/{self.owner}/{self.name}/issues?state=all&per_page=100")
                  if "pull_request" not in i]
        assert len(served) == issues
        for i in served:
            names = {x["name"] for x in i["labels"]}
            assert {ids[n] for n in names} == {str(x["id"]) for x in i["labels"]}, "a label's id is the listing's"
            self.truth[int(i["number"])] = {str(x["id"]) for x in i["labels"]}

    async def connector(self, *, team: bool = False) -> Any:  # noqa: ANN401
        from app.connectors.sources.github.connector import GithubConnector
        from app.connectors.sources.github_teams.connector import GitHubTeamsConnector

        cls, name, scope = ((GitHubTeamsConnector, Connectors.GITHUB_TEAMS.value, "team") if team
                            else (GithubConnector, Connectors.GITHUB.value, "personal"))
        return await self.org.add_connector(
            cls, name, "Github", auth={"authType": "API_TOKEN", "token": self.token},
            sync={"repo_ids": {"operator": "in", "type": "select", "value": [f"{self.owner}/{self.name}"]}},
            scope=scope, created_by=f"user-{self.org.user_key[self.email.lower()]}")

    async def run(self, connector: Any, what: str, *, full: bool) -> dict[str, Any]:  # noqa: ANN401
        """One sync, full as the platform runs one or an ordinary run, with its time and the simulator calls it made."""
        await self.call("POST", "/_sim/github/stats/reset")
        began = time.monotonic()
        if full:
            app_id = connector.connector_id
            await self.org.p.delete_sync_points_by_connector_id(connector_id=app_id)
            processor, seen = _begin_full_sync_run(connector, app_id)
            try:
                await bounded(f"{what} sync", connector.run_sync(), RUN_S)
                await _unlink_what_full_sync_missed(connector, app_id, self.org.p, self.org.logger, seen)
            finally:
                with contextlib.suppress(Exception):
                    processor.end_full_sync_run(app_id, seen)
        else:
            await bounded(f"{what} sync", connector.run_sync(), RUN_S)
        seconds = time.monotonic() - began
        stats = (await self.call("GET", "/_sim/github/stats")).json()
        labels = sum(v for k, v in stats["calls"].items() if k.endswith("/labels"))
        issues = sum(v for k, v in stats["calls"].items() if k.endswith("/issues"))
        out = {"seconds": round(seconds, 1), "calls": stats["total_calls"], "label_calls": labels,
               "issue_list_calls": issues}
        logger.warning("github.values_sim.run what=%s issues=%d seconds=%.1f calls=%d label_calls=%d issue_list_calls=%d",
                       what, len(self.truth), seconds, out["calls"], labels, issues)
        return out

    async def key(self, connector_id: str) -> str:
        definitions = await GenerationalCatalogStore(self.org.config).load(self.org.org)
        (d,) = [d for d in definitions if d.connector_id == connector_id and d.key.endswith(f":{self.repo_id}")]
        return d.key

    async def stored_maps(self, connector_id: str) -> dict[int, dict[str, Any]]:
        """Each issue's whole decoded value map, by issue number."""
        out: dict[int, dict[str, Any]] = {}
        for doc in await self.org.records(connector_id):
            if doc.get("recordType") != "TICKET":
                continue
            record = await self.org.p.get_document(doc["id"], CollectionNames.RECORDS.value)
            number = int(str(doc["externalRecordId"]).rsplit("/", 1)[-1])
            out[number] = decode_map(record, SOURCE_ATTRIBUTES) or {}
        return out

    async def stored_values(self, connector_id: str, key: str) -> dict[int, set[str]]:
        return {n: set(m.get(key) or []) for n, m in (await self.stored_maps(connector_id)).items()}

    async def ask(self, *, refused: bool = False, **args: Any) -> str:  # noqa: ANN401
        """``find_records`` as the sync account's user, with the stored catalog and coverage; ``refused``: the tool
        must refuse the ask."""
        user_id = f"user-{self.org.user_key[self.email.lower()]}"
        context = await self.org.context(self.email)
        mp = self.monkeypatch
        mp.setattr(op, "load_entity_access_context", AsyncMock(return_value=context))
        mp.setattr(op, "cite_listed_records", AsyncMock(return_value={}))
        mp.setattr(op, "remember_record_ids", MagicMock())
        mp.setattr(op, "note_retrieved_by", MagicMock())
        mp.setattr(op, "_caller_note", AsyncMock(return_value=""))
        state = _state()
        state.update(graph_provider=self.org.p, user_id=user_id, config_service=self.org.config,
                     current_time="2027-01-01T10:00:00+00:00", timezone="UTC")
        with bind(OrgContext(self.org.org, user_id, "user", "jwt", "it")):
            ok, text = await op.execute_find_records(state, **args)
        assert ok is not refused, text
        return text

    async def check_exact(self, connector_id: str, what: str) -> None:
        key = await self.key(connector_id)
        assert (await CoverageStore(self.org.config).load(self.org.org, connector_id)).get(key) == INDEXED, what
        assert await self.stored_values(connector_id, key) == self.truth, what
        for name in ("bug", "p1"):
            want = sum(1 for n in self.truth if name in _labels_of(n))
            text = await self.ask(where=[{"field": key, "in": [name]}], limit=0)
            assert text.splitlines()[0] == f"Total: {want} matching records you can open (exact)", (what, name, text)


async def _new_install(org: Org, monkeypatch: pytest.MonkeyPatch, issues: int) -> None:
    w = World(org, monkeypatch)
    await w.seed(issues)
    connector = await w.connector()
    run = await w.run(connector, "new_install.full", full=True)
    assert run["label_calls"] >= 1
    await w.check_exact(connector.connector_id, "new install")


async def _existing_install(org: Org, monkeypatch: pytest.MonkeyPatch, issues: int) -> None:
    w = World(org, monkeypatch)
    await w.seed(issues)
    connector = await w.connector()
    with monkeypatch.context() as off:
        off.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset())
        await w.run(connector, "existing_install.full_without_values", full=True)
    # No value written and no key indexed: the install synced before the connector wrote values.
    maps = await w.stored_maps(connector.connector_id)
    assert maps and all(not m for m in maps.values())
    assert INDEXED not in (await CoverageStore(org.config).load(org.org, connector.connector_id)).values()

    recorder = Recorder()
    org.processor.messaging_producer = recorder
    run = await w.run(connector, "existing_install.paced_reread", full=False)
    assert run["issue_list_calls"] >= -(-issues // 100), "the repository was listed from its first issue"
    assert recorder.events == [], "re-listing unchanged issues sends no record event"
    await w.check_exact(connector.connector_id, "existing install")


async def test_github_teams_writes_every_label_value_under_a_restricted_key(
        org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """The team connector runs the same label writer: one full sync stores every issue's values and the key reads
    ``indexed``. The repository is private and its grants are mirrored, so the key is restricted: nobody can name it,
    and asking for it answers as for a key that does not exist."""
    assert entities.writes_claims(Connectors.GITHUB_TEAMS), "GitHub Teams is on the writers list"
    w = World(org, monkeypatch)
    await w.seed(SMALL)
    connector = await w.connector(team=True)
    run = await w.run(connector, "teams.full", full=True)
    assert run["label_calls"] >= 1
    key = await w.key(connector.connector_id)
    (d,) = [d for d in await GenerationalCatalogStore(org.config).load(org.org) if d.key == key]
    assert (d.connector_name, d.visibility) == (Connectors.GITHUB_TEAMS.value, Visibility.RESTRICTED)
    assert (await CoverageStore(org.config).load(org.org, connector.connector_id)).get(key) == INDEXED
    assert await w.stored_values(connector.connector_id, key) == w.truth
    hidden = await w.ask(refused=True, where=[{"field": key, "in": ["bug"]}], limit=0)
    missing = await w.ask(refused=True, where=[{"field": f"{connector.connector_id}/labels:0", "in": ["bug"]}], limit=0)
    assert hidden.replace(key, "K") == missing.replace(f"{connector.connector_id}/labels:0", "K")


async def test_github_new_install_gives_an_exact_total(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    await _new_install(org, monkeypatch, SMALL)


async def test_github_existing_install_reaches_indexed_without_a_full_sync(
        org: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    await _existing_install(org, monkeypatch, SMALL)


@pytest.mark.parametrize("path", ["new", "existing"])
async def test_github_at_scale(org: Org, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    await (_new_install if path == "new" else _existing_install)(org, monkeypatch, AT_SCALE)
