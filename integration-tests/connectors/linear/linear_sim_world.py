# pyright: ignore-file

"""Linear against the connectors-simulator: a workspace the test owns, and who may read what in it.

The simulator answers Linear's GraphQL API (validated against Linear's published schema), its OAuth endpoints and
its file host. The connector calls Linear's fixed hosts over HTTPS (``api.linear.app``, ``uploads.linear.app``) and
PipesHub gives it no endpoint setting, so the stack puts a TLS front under those names in front of the simulator
and the PipesHub container trusts the run's CA
(deployment/docker-compose/integration/docker-compose.integration.linear-sim.yml). This process drives the simulator
through its control API on the published port (``LINEAR_SIM_URL``).

Each test loads a workspace (linear_sim_workspaces.py), or the simulator's generated one, creates a connector for
it, syncs, changes the workspace and syncs again. After a sync the simulator's oracle (``/_sim/linear/expected``,
Linear's visibility rules computed from the workspace alone) says who may read each issue, project, attachment,
document and file. Each of those people is a PipesHub account with the same e-mail, logged in, and opens every
record of the connector (``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely on). A
project, and what hangs on it, is expected for the readers of every synced team it belongs to. The differences:

  LEAK       a person opens a record Linear does not show them
  DENIED     Linear shows a person something the sync covers, and PipesHub refuses its record
  MISSING    something the sync's account sees, inside the filters, has no live record
  STALE      a record someone can still open of something trashed, deleted or outside the filters
  DUPLICATE  two live records for one Linear id
  TEAM       the synced teams (record groups) differ from the teams the account sees and the filter keeps
  UNSETTLED  opening a record answered neither 200 nor a refusal (after retries)
  SIM_UNMODELED / SIM_SPEC  the connector sent a request the simulator does not model, or one outside Linear's
             schema: the comparison would prove nothing

A record of something archived (not trashed) is tolerated, not required, under an archived issue (a first sync
does not list archived issues); an archived project and what hangs on it are required.

Only reserved example domains get accounts: a generated workspace can hold real people, and nothing here may
reach them.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from app.config.constants.arangodb import AppStatus
from connectors.linear.linear_sim_workspaces import API_KEY, OUTSIDER, people
from config import MONGO_DB_NAME, MONGO_URI
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, _wait_for_graph_user, log_in, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]
from pymongo import MongoClient

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

logger = logging.getLogger("linear-sim")

CONNECTOR_TYPE = "Linear"
SIM_URL_ENV = "LINEAR_SIM_URL"
SYNC_TIMEOUT_SEC = int(os.getenv("LINEAR_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("LINEAR_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = int(os.getenv("LINEAR_SIM_OPEN_CONCURRENCY", "8"))
# The probed people of the generated workspace: at least this many.
GENERATED_PEOPLE = int(os.getenv("LINEAR_SIM_PEOPLE", "16"))
EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net", "example")
MANUAL_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}
AUTO_INDEXING = {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": False}}
NOT_INDEXED = "AUTO_INDEX_OFF"
# connector.py file_record_id: a file's record is keyed by its URL and the record it hangs on.
FILE_PARENT_MARK = "#parent="


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def is_example(address: str) -> bool:
    domain = address.rsplit("@", 1)[-1].lower()
    return any(domain == d or domain.endswith("." + d) for d in EXAMPLE_DOMAINS)


def team_filter(team_ids: list[str], operator: str = "in") -> dict[str, Any]:
    return {"team_ids": {"operator": operator, "type": "list", "value": sorted(team_ids)}}


def date_filter(name: str, after_ms: int | None = None, before_ms: int | None = None) -> dict[str, Any]:
    operator = "is_between" if after_ms and before_ms else ("is_after" if after_ms else "is_before")
    return {name: {"operator": operator, "type": "datetime", "value": {"start": after_ms, "end": before_ms}}}


def patiently(call: Callable[[], Any], attempts: int = 10) -> Any:
    """An admin API call, again while the stack answers 429, 502 or 503 (a busy shared stack does)."""
    for attempt in range(attempts):
        try:
            result = call()
        except PipeshubClientError as exc:
            if not any(f"HTTP {c}" in str(exc) for c in (429, 502, 503)) or attempt == attempts - 1:
                raise
            time.sleep(min(3 * (attempt + 1), 20))
            continue
        if isinstance(result, requests.Response) and result.status_code in (429, 502, 503) \
                and attempt < attempts - 1:
            time.sleep(min(3 * (attempt + 1), 20))
            continue
        return result
    return None


class LinearSim:
    """The simulator's control API (``/_sim/...``, never faulted)."""

    def __init__(self, base_url: str, timeout: int = 300) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None, **params: Any) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, params=params or None,
                                 timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json() if resp.content else None

    def load(self, scenario: dict[str, Any] | None, behaviours: dict[str, Any] | None = None) -> None:
        """Loads a workspace, or serves the generated one again (``scenario`` None). Faults and switches are
        reset; only this simulator's own (``op-faults``, ``behaviours``) are used, never the core's fault file,
        which simulators of one data directory share."""
        if scenario is None:
            self.call("POST", "/_sim/linear/generated")
        else:
            assert self.call("PUT", "/_sim/linear/scenario", scenario).get("status") == "loaded"
        self.call("DELETE", "/_sim/linear/op-faults")
        self.call("DELETE", "/_sim/linear/behaviours")
        if behaviours:
            self.call("PUT", "/_sim/linear/behaviours", behaviours)
        self.call("POST", "/_sim/linear/stats/reset")

    def expected(self) -> dict[str, Any]:
        """The oracle, each reader list sent once (``readers=sets``) and put back in place."""
        x = self.call("GET", "/_sim/linear/expected", readers="sets")
        sets = x.pop("reader_sets", {})
        for kind in ("teams", "issues", "projects", "documents", "attachments", "links", "comments"):
            for row in x.get(kind, []):
                for k in ("readers", "linear_readers"):
                    if isinstance(row.get(k), str):
                        row[k] = sets[row[k]]
        return x

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        return self.call("POST", "/_sim/linear/ops", list(ops))["results"]

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Linear's API as the sync account (the simulator routes ``/graphql`` by path under its own name)."""
        resp = self.http.post(f"{self.base_url}/graphql", json={"query": query, "variables": variables or {}},
                              headers={"Authorization": API_KEY, "Host": "api.linear.app"}, timeout=self.timeout)
        body = resp.json()
        assert resp.status_code == 200 and not body.get("errors"), f"GraphQL: {resp.status_code} {str(body)[:300]}"
        return body["data"]


def _scoped(x: dict[str, Any], synced: set[str], issue_in: Callable[[dict[str, Any]], bool],
            project_in: Callable[[dict[str, Any]], bool]) -> dict[str, dict[str, Any]]:
    """External record id -> what Linear says about it: ``in_scope`` (the sync must hold it), ``required`` (a
    record must exist), ``readers`` (lower-case e-mails). The rules of the simulator's harness/linear/world.py."""
    issues = {i["key"]: i for i in x["issues"]}
    projects = {p["key"]: p for p in x["projects"]}
    teams = {t["key"]: t for t in x["teams"]}
    out: dict[str, dict[str, Any]] = {}

    def lower(emails: Iterable[str]) -> set[str]:
        return {e.lower() for e in emails}

    live = {k: i for k, i in issues.items()
            if i["visible_to_viewer"] and not i["trashed"] and i["team"] in synced and issue_in(i)}
    for key, issue in issues.items():
        out[issue["id"]] = {"kind": "TICKET", "name": issue["identifier"], "in_scope": key in live,
                            "readers": lower(issue["readers"]), "required": not issue["archived"]}
    for kind, record_type in (("attachments", "LINK"), ("documents", "WEBPAGE")):
        for row in x[kind]:
            if row["owner_kind"] != "issue":
                continue
            owner = issues[row["owner"]]
            out[row["id"]] = {"kind": record_type, "name": row["key"],
                              "in_scope": row["owner"] in live and not row["trashed"],
                              "readers": lower(row["readers"]), "required": not owner["archived"]}
    for key, project in projects.items():
        mine = [teams[k] for k in project["teams"] if k in synced]
        readers = {e.lower() for t in mine for e in t["readers"]}
        in_scope = bool(mine) and project["visible_to_viewer"] and not project["trashed"] and project_in(project)
        out[project["id"]] = {"kind": "PROJECT", "name": project["name"], "in_scope": in_scope, "readers": readers,
                              "required": True}
        for row in x["documents"]:
            if row["owner_kind"] == "project" and row["owner"] == key:
                out[row["id"]] = {"kind": "WEBPAGE", "name": row["key"], "in_scope": in_scope and not row["trashed"],
                                  "readers": readers, "required": True}
        for row in x["links"]:
            if row["owner"] == key:
                out[row["id"]] = {"kind": "LINK", "name": row["key"], "in_scope": in_scope, "readers": readers,
                                  "required": True}
    for upload in x["uploads"]:
        for ref in upload["linked_from"]:
            if ref["image"]:
                continue  # images are inlined into the indexed text, not records
            if ref["kind"] == "issue":
                owner = issues[ref["key"]]
                in_scope, readers = ref["key"] in live, lower(owner["readers"])
            else:
                owner = projects[ref["key"]]
                in_scope, readers = out[owner["id"]]["in_scope"], out[owner["id"]]["readers"]
            out[f"{upload['url']}{FILE_PARENT_MARK}{owner['id']}"] = {
                "kind": "FILE", "name": upload["key"], "in_scope": in_scope, "readers": readers,
                # A file linked only from a document hangs on the document's owner and is not always listed.
                "required": ref["where"] != "document" and (ref["kind"] != "issue" or not owner["archived"])}
    return out


@dataclass
class Prober:
    """Someone who opens records: a probed account, or the connector's creator (the org admin)."""

    email: str
    user: SecondUser | None  # None: the admin client
    expect_as: str  # whose Linear view this person should get


class LinearWorld:
    """One test's workspace, its connector, and the comparison between them."""

    def __init__(self, sim: LinearSim, client: PipeshubClient, graph: Any, accounts: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.client = client
        self.graph = graph
        self.accounts = accounts
        self.connector_id: str | None = None
        self.probed: list[Prober] = []
        self.team_scope: tuple[str, set[str]] | None = None  # (operator, team keys) of the team filter
        self.issue_in: Callable[[dict[str, Any]], bool] = lambda issue: True
        self.project_in: Callable[[dict[str, Any]], bool] = lambda project: True
        self.last_report: dict[str, dict[str, int]] = {}
        self.orphans: list[dict[str, Any]] = []
        self.x: dict[str, Any] = {}

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, scenario: dict[str, Any] | None, *, behaviours: dict[str, Any] | None = None,
                    sync_filters: dict[str, Any] | None = None, manual_indexing: bool = True,
                    indexing: dict[str, Any] | None = None, enable: bool = True,
                    api_key: str = API_KEY) -> str | None:
        """Loads the workspace (None: the generated one), creates a connector for it (manual indexing by default:
        these tests are about who sees what) and runs its first sync."""
        self.sim.load(scenario, behaviours)
        self.x = self.sim.expected()
        emails = {u["email"].lower() for u in self.x["users"]}
        self.probed = [Prober(e, u, e) for e, u in self.accounts.items() if e in emails or e == OUTSIDER]
        # The connector's creator (the org admin, nobody in Linear) reaches what the connector's account reaches.
        self.probed.append(Prober("creator (admin)", None, self.x["viewer"]["email"].lower()))
        config = {"auth": {"authType": "API_TOKEN", "apiToken": api_key}}
        instance = patiently(lambda: self.client.create_connector(
            connector_type=CONNECTOR_TYPE, instance_name=f"Linear (it-linear) {uuid.uuid4().hex[:8]}",
            scope="team", config=config, auth_type="API_TOKEN"))
        assert instance.connector_id, "Connector must have a valid ID"
        self.connector_id = instance.connector_id
        self.set_filters(sync_filters, manual_indexing=manual_indexing, indexing=indexing)
        if not enable:
            return None
        return await self.enable()

    def set_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True,
                    indexing: dict[str, Any] | None = None) -> None:
        """Sync and indexing filters; the connector must be off (``disable``) unless it was never enabled."""
        values = {**(MANUAL_INDEXING if manual_indexing else AUTO_INDEXING), **(indexing or {})}
        filters = {"sync": {"values": sync_filters or {}}, "indexing": {"values": values}}
        patiently(lambda: self.client.update_connector_filters_sync_config(self.connector_id, filters=filters))

    async def enable(self) -> str | None:
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        stats = self.sim.call("GET", "/_sim/linear/stats")
        assert sum((stats.get("operations") or {}).values()) > 0, (
            f"the connector never called the Linear simulator (sync outcome {outcome}, stats {str(stats)[:300]})")
        return outcome

    async def disable(self) -> None:
        await self._wait_idle()
        patiently(lambda: self.client.toggle_sync(self.connector_id, enable=False))

    async def change_filters(self, sync_filters: dict[str, Any] | None = None, *, manual_indexing: bool = True,
                             indexing: dict[str, Any] | None = None) -> str | None:
        """Turns the connector off, changes its filters and turns it on again, as the UI does; the outcome of the
        sync that follows."""
        await self.disable()
        self.set_filters(sync_filters, manual_indexing=manual_indexing, indexing=indexing)
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        for path in ("/_sim/linear/op-faults", "/_sim/linear/behaviours"):
            try:
                self.sim.call("DELETE", path)
            except (requests.RequestException, RuntimeError):
                logger.exception("Could not reset %s", path)
        if os.getenv("LINEAR_SIM_KEEP_CONNECTOR") == "1" or not self.connector_id:
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                patiently(action)
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- the source -----------------------------------------------------------------------------------

    def ops(self, *ops: dict[str, Any]) -> list[Any]:
        return self.sim.ops(*ops)

    def oracle(self) -> dict[str, Any]:
        self.x = self.sim.expected()
        return self.x

    def team_id(self, key: str) -> str:
        return next(t["id"] for t in self.x["teams"] if t["key"] == key)

    def issue(self, key: str) -> dict[str, Any]:
        return next(i for i in self.oracle()["issues"] if i["key"] == key)

    def ext_id(self, kind: str, key: str) -> str:
        return next(r["id"] for r in self.oracle()[kind] if r["key"] == key)

    def op_faults(self, *rules: dict[str, Any]) -> None:
        self.sim.call("PUT", "/_sim/linear/op-faults", list(rules))

    def clear_op_faults(self) -> None:
        """Removes the faults, failing when none fired: a test whose fault the connector never reached proves
        nothing."""
        log = self.sim.call("GET", "/_sim/linear/op-faults").get("log") or []
        self.sim.call("DELETE", "/_sim/linear/op-faults")
        assert log, "no injected fault fired, so the test proves nothing"

    # ---- PipesHub -------------------------------------------------------------------------------------

    def _connector(self) -> dict[str, Any]:
        return patiently(lambda: self.client.get_connector(self.connector_id))

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _ended_after(self, before: int) -> str | None:
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._connector()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any], *, queued_retries: int = 3) -> str | None:
        """Trigger a run and wait for the product to record its end; the outcome it recorded. A run the platform
        had queued already is waited out first, so the run asked for is the one that ends last."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        try:
            patiently(trigger)
        except PipeshubClientError as exc:
            if "HTTP 409" not in str(exc) or not queued_retries:
                raise
            await self._ended_after(before)
            return await self._run(trigger, queued_retries=queued_retries - 1)
        return await self._ended_after(before)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def _query(self, neo4j: str, arango: str) -> list[dict[str, Any]]:
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            return list(await self.graph.execute_query(arango, bind_vars=params) or [])
        return list(await self.graph.client.execute_query(neo4j, params) or [])

    async def records(self) -> list[dict[str, Any]]:
        """Live records of the connector; placeholders (stubs of a parent outside the scope) left out."""
        rows = await self._query(
            "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
            "r.recordName AS recordName, r.recordType AS recordType, r.isDeleted AS isDeleted, "
            "r.isPlaceholder AS isPlaceholder, r.indexingStatus AS indexingStatus",
            "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: r.externalRecordId, "
            "recordName: r.recordName, recordType: r.recordType, isDeleted: r.isDeleted, "
            "isPlaceholder: r.isPlaceholder, indexingStatus: r.indexingStatus}")
        return [r for r in rows if not r.get("isDeleted") and not r.get("isPlaceholder")]

    async def record_groups(self) -> set[str]:
        rows = await self._query(
            "MATCH (g:RecordGroup {connectorId: $c}) RETURN g.externalGroupId AS externalGroupId, "
            "g.isDeletedAtSource AS gone",
            "FOR g IN recordGroups FILTER g.connectorId == @c RETURN {externalGroupId: g.externalGroupId, "
            "gone: g.isDeletedAtSource}")
        return {str(g["externalGroupId"]) for g in rows if not g.get("gone")}

    async def record_of(self, ext: str) -> dict[str, Any] | None:
        return next((r for r in await self.records() if r["externalRecordId"] == ext), None)

    # ---- the comparison --------------------------------------------------------------------------------

    def synced_teams(self) -> set[str]:
        keys = {t["key"] for t in self.x["teams"] if t["visible_to_viewer"] and not t["archived"]}
        if self.team_scope:
            operator, chosen = self.team_scope
            keys = keys - chosen if operator == "not_in" else keys & chosen
        return keys

    def scope(self) -> dict[str, dict[str, Any]]:
        return _scoped(self.x, self.synced_teams(), self.issue_in, self.project_in)

    def _open(self, prober: Prober, record_id: str) -> int:
        """The status of opening a record as ``prober``; a rate limit or a busy stack is waited out and an expired
        login renewed."""
        status = 0
        for attempt in range(8):
            if prober.user is None:
                resp = self.client.request("GET", f"/api/v1/knowledgeBase/record/{record_id}")
            else:
                u = prober.user
                resp = requests.get(f"{u.base_url}/api/v1/knowledgeBase/record/{record_id}", headers=u.headers,
                                    timeout=u.timeout)
            status = resp.status_code
            if status == 401 and prober.user is not None:
                prober.user.token = log_in(prober.user.base_url, prober.user.email, prober.user.timeout)
                continue
            if status == 429 or status >= 500:
                time.sleep(min(2 ** attempt, 20))
                continue
            return status
        return status

    async def _who_opens(self, records: list[dict[str, Any]]) -> dict[tuple[str, str], int]:
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(prober: Prober, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                return (prober.email, record_id), await asyncio.to_thread(self._open, prober, record_id)

        return dict(await asyncio.gather(*(one(p, r["id"]) for r in records for p in self.probed)))

    async def differences(self) -> list[dict[str, Any]]:
        self.oracle()
        scope = self.scope()
        records = await self.records()
        problems: list[dict[str, Any]] = []
        by_external: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_external[record["externalRecordId"]].append(record)
        for ext, item in scope.items():
            if item["in_scope"] and item["required"] and ext not in by_external:
                problems.append({"type": "MISSING", "kind": item["kind"], "item": item["name"], "id": ext})
        for ext, recs in by_external.items():
            if len(recs) > 1:
                problems.append({"type": "DUPLICATE", "item": recs[0]["recordName"], "id": ext})
        teams = {t["key"]: t for t in self.x["teams"]}
        wanted = {teams[k]["id"] for k in self.synced_teams()}
        # A team a sync filter leaves out keeps its group (its records unreadable): not a difference here.
        kept = {t["id"] for t in teams.values() if t["visible_to_viewer"] and not t["archived"]} - wanted
        groups = await self.record_groups()
        team_ids = {t["id"] for t in teams.values()}
        if wanted - groups or (groups & team_ids) - wanted - kept:
            problems.append({"type": "TEAM", "missing": sorted(teams_by_id(teams, wanted - groups)),
                             "extra": sorted(teams_by_id(teams, (groups & team_ids) - wanted - kept))})
        opened = await self._who_opens(records)
        # Records of something gone or out of the filters that nobody opens: a full sync takes their grants off
        # (app/services/graph_db/common/full_sync_unlink.py) but keeps them. Not a difference; kept for the tests.
        self.orphans = [{"kind": r.get("recordType"), "item": r["recordName"], "id": r["externalRecordId"]}
                        for r in records if not (scope.get(r["externalRecordId"]) or {}).get("in_scope")
                        and not any(opened[(p.email, r["id"])] == 200 for p in self.probed)]
        report: dict[str, Counter] = {p.email: Counter() for p in self.probed}
        for record in records:
            item = scope.get(record["externalRecordId"])
            for prober in self.probed:
                status = opened[(prober.email, record["id"])]
                if status != 200 and status not in NO_ACCESS_STATUSES:
                    problems.append({"type": "UNSETTLED", "user": prober.email, "item": record["recordName"],
                                     "status": status})
                    continue
                can_open = status == 200
                report[prober.email]["pipeshub"] += can_open
                if item is None or not item["in_scope"]:
                    if can_open:
                        problems.append({"type": "STALE", "user": prober.email, "item": record["recordName"],
                                         "kind": record.get("recordType"),
                                         "why": "gone from Linear" if item is None else "trashed or out of scope"})
                    continue
                source_can = prober.expect_as in item["readers"]
                if can_open and not source_can:
                    problems.append({"type": "LEAK", "user": prober.email, "item": item["name"], "kind": item["kind"]})
                elif source_can and not can_open:
                    problems.append({"type": "DENIED", "user": prober.email, "item": item["name"],
                                     "kind": item["kind"], "status": status})
        for prober in self.probed:
            report[prober.email]["linear"] = sum(1 for ext, i in scope.items()
                                                 if i["in_scope"] and prober.expect_as in i["readers"]
                                                 and ext in by_external)
        self.last_report = {e.split("@")[0]: dict(c) for e, c in report.items()}
        problems += [{"type": "SIM_UNMODELED", **e} for e in self.sim.call("GET", "/_sim/linear/unmodeled") or []
                     if str(e.get("host", "")).split(":")[0] in ("api.linear.app", "linear.app", "uploads.linear.app", "")]
        problems += [{"type": "SIM_SPEC", **e} for e in self.sim.call("GET", "/_sim/linear/spec-problems") or []]
        return problems

    async def assert_matches_source(self, label: str, *, allow: Callable[[dict[str, Any]], bool] | None = None,
                                    settle: bool = True) -> list[dict[str, Any]]:
        """Every probed person opens exactly the records Linear shows them, and nothing is missing, stale or stored
        twice. ``allow(problem)`` names known differences (a known PipesHub bug); they are returned for the test to
        assert on."""
        deadline = time.monotonic() + (SETTLE_TIMEOUT_SEC if settle else 0)
        while True:
            found = await self.differences()
            problems = [p for p in found if not (allow and allow(p))]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s: per person (PipesHub opens / Linear shows): %s; kept unreadable: %d", label,
                    self.last_report, len(self.orphans))
        assert not problems, (
            f"{label}: PipesHub differs from Linear in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}; per person: {self.last_report}")
        return [p for p in found if allow and allow(p)]


def teams_by_id(teams: dict[str, dict[str, Any]], ids: set[str]) -> list[str]:
    return [k for k, t in teams.items() if t["id"] in ids]


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def linear_sim() -> LinearSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Linear simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = LinearSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


def _has_credentials(address: str) -> bool:
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
    try:
        return client[MONGO_DB_NAME].userCredentials.count_documents({"email": address}) > 0
    finally:
        client.close()


def account(client: PipeshubClient, address: str, name: str) -> SecondUser | None:
    """A logged-in PipesHub account with this e-mail (connector permissions are keyed by it): one that signs in with
    the suite's password, else a new one. None when it has a password this suite does not know, which it never
    overwrites: on a shared stack someone else signs in with it. Kept after the session, as the other simulator
    suites do: a deleted e-mail cannot join the org again."""
    assert is_example(address), f"{address} is not under a reserved example domain"
    for attempt in range(6):
        try:
            try:
                token = log_in(client.base_url, address, client.timeout_seconds)
            except (requests.HTTPError, RuntimeError) as exc:
                if "429" in str(exc):
                    raise
                token = None
            if token:
                graph_user = _wait_for_graph_user(client, address)
                return SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                                  email=address, token=token, base_url=client.base_url,
                                  timeout=client.timeout_seconds)
            if _has_credentials(address):
                logger.warning("%s already has a password this suite does not know; not probed", address)
                return None
            return source_user_account(client, address, name)
        except (RuntimeError, requests.HTTPError) as exc:
            if "429" not in str(exc) or attempt == 5:
                raise
            time.sleep(20 * (attempt + 1))
    raise AssertionError("unreachable")


@pytest.fixture(scope="session")
def linear_sim_people(linear_sim: LinearSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """An account for every person of the test workspace but the app user and nora (who has none, on purpose),
    and for an outsider who is nobody in Linear."""
    pipeshub_client._ensure_access_token()
    made = {address.lower(): account(pipeshub_client, address.lower(), f"Linear sim {name}")
            for address, name in people()}
    return {address: user for address, user in made.items() if user is not None}


@pytest_asyncio.fixture(loop_scope="session")
async def linear_world(linear_sim: LinearSim, linear_sim_people: dict[str, SecondUser],
                       pipeshub_client: PipeshubClient, graph_provider: Any) -> AsyncGenerator[LinearWorld, None]:
    world = LinearWorld(linear_sim, pipeshub_client, graph_provider, linear_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
