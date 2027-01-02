"""The Slack record fields, read from what the real Slack Workspace connector writes into Neo4j or PostgreSQL after it
syncs the Slack simulator (connectors-simulator, ``connsim serve slack``).

The in-process twin of ``integration-tests/connectors/slack/slack_sim_fields_test.py``, which runs the same cases
through the whole PipesHub stack. Here the connector, its Slack SDK client, ``DataSourceEntitiesProcessor``,
``GraphDataStore`` and the graph provider are the product's; the configuration store and the broker are stand-ins.
The SDK client is pointed at the simulator; every Slack call of the run goes there.

  TC-SLSIM-FIELD-001  who posted: HUMAN, APP, MIXED, and an incoming webhook keyed by its bot id with no name
  TC-SLSIM-FIELD-002  in a thread: a root's channel record no, its thread's records yes, and a channel record of a
                      reply also sent to the channel yes
  TC-SLSIM-FIELD-003  links: a rich_text link, a mrkdwn link in a section, a legacy attachment's title_link; plain text
                      none
  TC-SLSIM-FIELD-004  channel kind: PUBLIC and PRIVATE
  TC-SLSIM-FIELD-005  app messages not indexed marks the connector; a full sync with them indexed clears the mark
  TC-SLSIM-FIELD-006  authors: a member's post names them, a post the same member made through an app names nobody,
                      and a burst where they typed one message and an app posted another names them
  TC-SLSIM-FIELD-007  channel sharing: a Slack Connect channel EXTERNAL (and PRIVATE), a workspace channel NONE
  TC-SLSIM-FIELD-008  files and edits: has_file, edited, and each file's extension from its name, not Slack's code

Environment: SLACK_SIM_URL (unset skips), NEO4J_IT_URI / NEO4J_IT_PASSWORD, PG_CORE_URL.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import uuid
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import slack_sdk

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync import sync_runner
from app.connectors.sources.slack.team import connector as team_module
from app.connectors.sources.slack.team.connector import (
    BURST_WINDOW_SECONDS,
    SlackConnector,
)
from app.modules.retrieval.entity_permissions import AdmittedIds
from app.modules.retrieval.record_query.evaluate import field_value
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.sources.client.slack import slack as slack_client
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_neo4j,
    connect_postgres,
)
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

SIM = os.environ.get("SLACK_SIM_URL", "").rstrip("/")
GENERAL, SECRET = "C0000001", "C0000003"
AUTHORED_BY = "AUTHORED_BY"
APP_A = {"id": "A0SIMAPP01", "bot_id": "B0SIMAPP01", "name": "Build Watcher"}
APP_B = {"id": "A0SIMAPP02", "bot_id": "B0SIMAPP02", "name": "Deploy Bell"}
HOOK = {"bot_id": "B0SIMHOOK1", "username": "Dana Example"}
logger = logging.getLogger("slack-sim-fields")


class Producer:
    async def initialize(self) -> None:
        return None

    async def send_message(self, topic: str, message: Any, key: str | None = None, **_: Any) -> bool:  # noqa: ANN401
        return True

    async def send_messages(self, topic: str, items: list[Any], **_: Any) -> list[bool]:  # noqa: ANN401
        return [True] * len(items)

    async def cleanup(self) -> None:
        return None


class ConfigService:
    """The connector's config at its key; every other key kept as written."""

    def __init__(self, connector_id: str, config: dict[str, Any]) -> None:
        self.path = f"/services/connectors/{connector_id}/config"
        self.kv: dict[str, Any] = {self.path: config}

    async def get_config(self, path: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return json.loads(json.dumps(self.kv[path])) if path in self.kv else default

    async def set_config(self, path: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        self.kv[path] = json.loads(json.dumps(value))
        return True

    async def compare_and_set_config(self, path: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        if await self.get_config(path) != expected:
            return False
        return await self.set_config(path, new)

    async def create_config_if_absent(self, path: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        if path in self.kv:
            return False
        self.kv[path] = json.loads(json.dumps(value))
        return True

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.kv if k.startswith(directory)]


bridge_cas_class(ConfigService)


def _sim(method: str, path: str, body: Any = None) -> Any:  # noqa: ANN401
    resp = httpx.request(method, f"{SIM}{path}", json=body, timeout=120)
    resp.raise_for_status()
    return resp.json() if resp.content else None


def _history(channel: str) -> list[dict[str, Any]]:
    bot = _sim("GET", "/_sim/slack/tokens")["bot"]
    out, cursor = [], ""
    while True:
        body = httpx.post(f"{SIM}/api/conversations.history", data={"channel": channel, "limit": "200", "cursor": cursor},
                          headers={"Authorization": f"Bearer {bot}"}, timeout=120).json()
        assert body.get("ok"), body
        out += body["messages"]
        cursor = (body.get("response_metadata") or {}).get("next_cursor", "")
        if not cursor:
            return out


def _poster(channel: str) -> str:
    world = _sim("GET", "/_sim/slack/expected")
    people = world["users"]
    return next(uid for uid in world["channels"][channel]["members"]
                if uid in people and people[uid]["active"] and not people[uid]["guest"])


def _quiet_slots(channel: str, n: int, span_s: int) -> list[float]:
    """``n`` start times with ``span_s`` seconds free and no message within two burst windows either side."""
    taken = sorted(float(m["ts"]) for m in _history(channel))
    margin, out, t = 2 * BURST_WINDOW_SECONDS, [], time.time() - 2 * 86400
    while len(out) < n:
        if not any(t - margin <= x <= t + span_s + margin for x in taken):
            out.append(t)
            t -= span_s + 2 * margin
        else:
            t -= 600
        assert t > time.time() - 25 * 86400, "no quiet stretch left in the sync window"
    return out


def _post(channel: str, at: float, **op: Any) -> str:  # noqa: ANN401
    op.setdefault("user", _poster(channel))
    us = _sim("POST", "/_sim/slack/ops", [{"op": "post", "channel": channel, "at": at, **op}])["applied"][0]["ts"]
    return f"{us // 1_000_000}.{us % 1_000_000:06d}"


def _filters(*, bot_messages: bool | None = None) -> dict[str, Any]:
    index = {} if bot_messages is None else {
        "bot_messages": {"operator": "is", "type": "boolean", "value": bot_messages}}
    return {"sync": {"values": {}}, "indexing": {"values": index}}


class World:
    """One org, one Slack Workspace connector on the simulator's bot token, over one graph store."""

    def __init__(self, graph: Any, org: str) -> None:  # noqa: ANN401
        self.graph, self.org = graph, org
        self.connector_id = f"slack-sim-{uuid.uuid4().hex[:10]}"
        self.config = ConfigService(self.connector_id, {
            "auth": {"authType": "API_TOKEN", "apiToken": _sim("GET", "/_sim/slack/tokens")["bot"]},
            "filters": _filters()})
        self.processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), self.config)
        self.processor.org_id = org
        self.processor.messaging_producer = Producer()
        self.connector: SlackConnector | None = None

    async def setup(self) -> None:
        now = get_epoch_timestamp_in_ms()
        assert await self.graph.batch_upsert_nodes(
            [{"id": self.org, "name": "Acme", "accountType": "enterprise", "isActive": True,
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], collection=CollectionNames.ORGS.value)
        assert await self.graph.batch_upsert_nodes(
            [{"id": self.connector_id, "orgId": self.org, "name": "Slack", "type": Connectors.SLACK_WORKSPACE.value,
              "appGroup": "Slack", "scope": "team", "isActive": True, "isConfigured": True, "isAuthenticated": True,
              "authType": "API_TOKEN", "createdBy": "it-admin", "createdAtTimestamp": now,
              "updatedAtTimestamp": now}], collection=CollectionNames.APPS.value)

    def refilter(self, **flags: bool) -> None:
        self.config.kv[self.config.path]["filters"] = _filters(**flags)

    async def sync(self, *, full: bool = False) -> None:
        if self.connector is None:
            self.connector = SlackConnector(logger, self.processor, GraphDataStore(logger, self.graph), self.config,
                                            self.connector_id, "team", "it-admin")

            async def notify(**_: Any) -> None:  # noqa: ANN401
                return None

            self.connector.notify = notify  # type: ignore[method-assign]
            assert await self.connector.init()
            # Slack's per-minute tiers would stretch a run to hours; the simulator has none.
            self.connector.rate_limiter = team_module.RateLimiter(limits=dict.fromkeys(range(1, 5), 10**6), headroom=1.0)
        if full:
            await self.graph.delete_sync_points_by_connector_id(connector_id=self.connector_id)
        await sync_runner.run_sync_task(self.connector, self.connector_id, self.graph, logger,
                                        start_status="FULL_SYNCING" if full else "SYNCING")

    async def messages(self) -> list[dict[str, Any]]:
        """The connector's live chat records as the record query reads them, each with its external id."""
        nodes = [n for n in await self.graph.get_nodes_by_filters(
                     CollectionNames.RECORDS.value, {"connectorId": self.connector_id})
                 if n.get("recordType") == "MESSAGE" and not n.get("isDeleted")]
        ext = {(n.get("id") or n.get("_key")): n for n in nodes}
        rows = await self.graph.get_record_query_rows(
            self.org, admitted=AdmittedIds.for_system_job(self.org, list(ext)), pushdown=Pushdown())
        return [{**r, "externalRecordId": ext[r["_key"]].get("externalRecordId"),
                 "externalGroupId": ext[r["_key"]].get("externalGroupId")} for r in rows if r.get("_key") in ext]

    async def app_messages_skipped(self) -> Any:  # noqa: ANN401
        doc = await self.graph.get_document(self.connector_id, CollectionNames.APPS.value)
        return (doc or {}).get("appMessagesSkipped")


def _channel_record(rows: list[dict[str, Any]], channel: str, ts: str) -> dict[str, Any]:
    """The channel record starting at ``ts``: a message alone is stored under its ts, a burst under its first."""
    for r in rows:
        if r["externalRecordId"] in (ts, f"burst_{channel}_{ts}"):
            return r
    raise AssertionError(f"no channel record starts at {channel} {ts}")


def _thread_records(rows: list[dict[str, Any]], channel: str, thread_ts: str) -> list[dict[str, Any]]:
    return [r for r in rows if str(r["externalRecordId"]).startswith(f"thread_burst_{channel}_{thread_ts}_")]


def _message(row: dict[str, Any]) -> dict[str, Any]:
    return row.get("message") or {}


async def _drop_neo4j_org(graph: Any, org: str) -> None:  # noqa: ANN401
    await graph.client.execute_query("MATCH (n) WHERE n.orgId = $org OR n.id = $org DETACH DELETE n",
                                     parameters={"org": org})


@pytest.fixture(params=["neo4j", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    if not SIM:
        pytest.skip("set SLACK_SIM_URL to a Slack simulator (connsim serve slack)")
    monkeypatch.setattr(slack_client, "WebClient", lambda **kw: slack_sdk.WebClient(base_url=f"{SIM}/api/", **kw))
    async with contextlib.AsyncExitStack() as cleanup:
        if request.param == "postgres":
            graph, _db, org = await cleanup.enter_async_context(connect_postgres(logger))
        else:
            try:
                graph = await connect_neo4j(logger, monkeypatch)
            except Exception as exc:  # reported as a skip or a failure by backend_unavailable
                backend_unavailable("neo4j", exc)
            org = f"org-slacksim-{uuid.uuid4().hex[:8]}"
            # Each run syncs a fresh workspace into a shared database: the callbacks run last in, first out, so the
            # org's nodes go before the driver closes.
            cleanup.push_async_callback(graph.disconnect)
            cleanup.push_async_callback(_drop_neo4j_org, graph, org)
        _sim("POST", "/_sim/reset")
        w = World(graph, org)
        await w.setup()
        try:
            yield w
        finally:
            if w.connector is not None:
                await w.connector.cleanup()


async def test_tc_slsim_field_001_who_posted(world: World) -> None:
    person, app, mixed, hook = _quiet_slots(GENERAL, 4, 120)
    posted = {
        "person": _post(GENERAL, person, text="Standup notes"),
        "app": _post(GENERAL, app, text="Build 412 passed", app=APP_A),
        "mixed": _post(GENERAL, mixed, text="Deploying now"),
        "hook": _post(GENERAL, hook, text="Nightly export done", webhook=HOOK),
    }
    _post(GENERAL, mixed + 60, text="Deploy 88 finished", app=APP_B)
    await world.sync(full=True)
    rows = await world.messages()
    got = {k: _message(_channel_record(rows, GENERAL, ts)) for k, ts in posted.items()}
    seen = {k: (m.get("writerKind"), m.get("appIds"), m.get("appNames")) for k, m in got.items()}
    assert seen == {
        "person": ("HUMAN", [], []),
        "app": ("APP", [APP_A["id"]], [APP_A["name"]]),
        "mixed": ("MIXED", [APP_B["id"]], [APP_B["name"]]),
        "hook": ("APP", [HOOK["bot_id"]], [""]),
    }
    assert field_value(_channel_record(rows, GENERAL, posted["mixed"]), "posting_app") == [APP_B["id"]]


async def test_tc_slsim_field_002_in_thread(world: World) -> None:
    (start,) = _quiet_slots(GENERAL, 1, 4 * BURST_WINDOW_SECONDS)
    root = _post(GENERAL, start, text="Release checklist")
    _post(GENERAL, start + 60, text="Docs are done", thread_ts=root)
    shout = _post(GENERAL, start + 3 * BURST_WINDOW_SECONDS, text="Release is out", thread_ts=root, broadcast=True)
    await world.sync(full=True)
    rows = await world.messages()
    assert _message(_channel_record(rows, GENERAL, root)).get("inThread") is False
    threads = _thread_records(rows, GENERAL, root)
    # The reply and the broadcast are burst windows apart: two thread records, whatever the first one starts at.
    assert len(threads) == 2, [r["externalRecordId"] for r in threads]
    assert {_message(r).get("inThread") for r in threads} == {True}
    # A reply also sent to the channel may be held in the channel too; a record of it there is still in a thread.
    copies = [r for r in rows if r["externalRecordId"] in (shout, f"burst_{GENERAL}_{shout}")]
    assert {_message(r).get("inThread") for r in copies} <= {True}, copies


async def test_tc_slsim_field_003_links(world: World) -> None:
    rich, mrkdwn, attached, plain = _quiet_slots(GENERAL, 4, 60)
    rich_blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
        {"type": "text", "text": "the runbook"}, {"type": "link", "url": "https://docs.example.com/runbook", "text": "here"}]}]}]
    section = [{"type": "section", "text": {"type": "mrkdwn", "text": "see <https://wiki.example.com/oncall|on call>"}}]
    legacy = [{"fallback": "Status", "title": "Status page", "title_link": "https://status.example.com/"}]
    posted = {
        "rich": _post(GENERAL, rich, text="the runbook here", blocks=rich_blocks),
        "mrkdwn": _post(GENERAL, mrkdwn, text="see on call", blocks=section),
        "attached": _post(GENERAL, attached, text="status", attachments=legacy),
        "plain": _post(GENERAL, plain, text="no address in this one"),
    }
    await world.sync(full=True)
    rows = await world.messages()
    got = {k: _message(_channel_record(rows, GENERAL, ts)).get("hasLinks") for k, ts in posted.items()}
    assert got == {"rich": True, "mrkdwn": True, "attached": True, "plain": False}


async def test_tc_slsim_field_004_channel_kind(world: World) -> None:
    await world.sync(full=True)
    rows = await world.messages()
    kinds = {r["externalRecordId"]: field_value(r, "channel_type") for r in rows}
    general = {field_value(r, "channel_type") for r in rows if r["externalGroupId"] == GENERAL}
    secret = {field_value(r, "channel_type") for r in rows if r["externalGroupId"] == SECRET}
    assert general == {"PUBLIC"} and secret == {"PRIVATE"}, kinds


async def test_tc_slsim_field_005_app_messages_mark(world: World) -> None:
    world.refilter(bot_messages=False)
    await world.sync(full=True)
    assert await world.app_messages_skipped() is True
    world.refilter(bot_messages=True)
    await world.sync()
    assert await world.app_messages_skipped() is True, "an incremental sync must not clear the mark"
    await world.sync(full=True)
    assert await world.app_messages_skipped() is None


def _author_emails(row: dict[str, Any]) -> list[str]:
    return sorted(p.get("email") or "" for p in row.get("people") or [] if p.get("role") == AUTHORED_BY)


async def test_tc_slsim_field_006_authors(world: World) -> None:
    member = _poster(GENERAL)
    email = _sim("GET", "/_sim/slack/expected")["users"][member]["email"]
    typed, through_app, both = _quiet_slots(GENERAL, 3, 120)
    posted = {
        "typed": _post(GENERAL, typed, user=member, text="Standup notes"),
        "app": _post(GENERAL, through_app, user=member, text="Build 412 passed", app=APP_A),
        "both": _post(GENERAL, both, user=member, text="Deploying now"),
    }
    _post(GENERAL, both + 60, user=member, text="Deploy 88 finished", app=APP_B)
    await world.sync(full=True)
    rows = await world.messages()
    got = {k: _author_emails(_channel_record(rows, GENERAL, ts)) for k, ts in posted.items()}
    assert got == {"typed": [email], "app": [], "both": [email]}


async def test_tc_slsim_field_007_channel_sharing(world: World) -> None:
    world_doc = _sim("GET", "/_sim/slack/expected")
    readable = set(world_doc["bot"]["channels"])
    shared = next(c for c, ch in world_doc["channels"].items() if ch["ext_shared"] and c in readable)
    await world.sync(full=True)
    rows = await world.messages()
    sharing = {g: {(field_value(r, "shared_channel"), field_value(r, "channel_type")) for r in rows
                   if r["externalGroupId"] == g} for g in (GENERAL, shared)}
    assert sharing == {GENERAL: {("NONE", "PUBLIC")}, shared: {("EXTERNAL", "PRIVATE")}}


async def test_tc_slsim_field_008_files_and_edits(world: World) -> None:
    with_files, edited, plain = _quiet_slots(GENERAL, 3, 300)
    posted = {
        "files": _post(GENERAL, with_files, text="notes attached",
                       files=[{"name": "notes.txt"}, {"name": "build.py"}, {"name": "photo.jpeg"}]),
        "edited": _post(GENERAL, edited, text="fixed typo", edited_at=edited + 120),
        "plain": _post(GENERAL, plain, text="nothing else here"),
    }
    await world.sync(full=True)
    rows = await world.messages()
    flags = {k: (_message(r := _channel_record(rows, GENERAL, ts)).get("hasAttachments"), _message(r).get("hasEdits"))
             for k, ts in posted.items()}
    assert flags == {"files": (True, False), "edited": (False, True), "plain": (False, False)}
    files = [n for n in await world.graph.get_nodes_by_filters(
                 CollectionNames.RECORDS.value, {"connectorId": world.connector_id})
             if n.get("recordType") == "FILE" and n.get("recordName") in ("notes.txt", "build.py", "photo.jpeg")]
    ids = [n.get("id") or n.get("_key") for n in files]
    file_rows = await world.graph.get_record_query_rows(
        world.org, admitted=AdmittedIds.for_system_job(world.org, ids), pushdown=Pushdown())
    by_id = {(n.get("id") or n.get("_key")): n.get("recordName") for n in files}
    got = {by_id[r["_key"]]: field_value(r, "extension") for r in file_rows if r.get("_key") in by_id}
    assert got == {"notes.txt": "txt", "build.py": "py", "photo.jpeg": "jpeg"}
