# pyright: ignore-file

"""Slack against the connectors-simulator: the workspace, its connector, and who may read what.

The simulator answers Slack's Web API with a generated workspace (``CONNSIM_SLACK_*`` sizes it): public and private
channels, a Slack Connect channel, an archived channel, DMs and group DMs, guests of both kinds, a deactivated user,
threads, bot posts, edits and files shared in one or two channels. The Slack Workspace connector calls slack.com
over HTTPS, so the stack answers that name from a TLS front (docker-compose.integration.slack-sim.yml); this process
drives the simulator through its control API on the published port (``SLACK_SIM_URL``).

Each test resets the workspace, creates a connector for it with the bot token, syncs, changes the workspace, syncs
again, and compares what PipesHub holds and lets each person open with two answers of the simulator:

* What the sync should hold: the bot token's own reading of every channel in scope (``conversations.history`` and
  ``conversations.replies``), cut to the messages the connector stores (no tombstones; replies belong to their
  thread; join and leave rows and broadcast replies may be held in the channel or not). Records are conversational bursts, so a message is held when a live record of its place
  (the channel, or its thread) spans its ts.
* Who may read it: the oracle (``/_sim/slack/expected``), which lists per person the conversations, messages and
  files they read in Slack. Each person with a PipesHub account opens every record of the connector
  (``GET /api/v1/knowledgeBase/record/:id``, the access check search and chat rely on).

The differences:

  LEAK        a person opens a record of a conversation, or a file, they cannot read in Slack
  DENIED      a person reads it in Slack but PipesHub refuses the record
  MISSING     a message or file in scope that no live record holds
  STALE       a live record that holds no live message in scope (deleted, filtered out, outside the window), or
              starts or ends at a message that is gone
  DUPLICATE   a message held by two live records of its place, or two live records with one external id
  UNSETTLED   opening a record answered neither 200 nor a refusal (a 5xx, an expired login)
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import requests
from helper.local_auth import log_in as log_in_with_password
from helper.record_access import record_access_status
from helper.second_user import NO_ACCESS_STATUSES, SecondUser, _wait_for_graph_user, source_user_account
from helper.source_credentials import source_unavailable
from pipeshub_client import PipeshubClient, PipeshubClientError  # type: ignore[import-not-found]

from app.config.constants.arangodb import AppStatus

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterable

    from helper.graph_provider import GraphProviderProtocol

logger = logging.getLogger("slack-sim")

CONNECTOR_TYPE = "Slack Workspace"
SIM_URL_ENV = "SLACK_SIM_URL"
BOT_TOKEN = "xoxb-connsim-bot"
SYNC_TIMEOUT_SEC = int(os.getenv("SLACK_SIM_SYNC_TIMEOUT_SEC", "900"))
SYNC_POLL_SEC = 3
SETTLE_TIMEOUT_SEC = int(os.getenv("SLACK_SIM_SETTLE_TIMEOUT_SEC", "90"))
SETTLE_POLL_SEC = 10
OPEN_CONCURRENCY = 8
# PipesHub accounts are made only for addresses in these domains (the simulator's own people). Anyone else in the
# workspace is a person without an account, unless SLACK_SIM_LOGINS names their existing login.
ACCOUNT_DOMAINS = tuple(d.strip().lower() for d in os.getenv("SLACK_SIM_ACCOUNT_DOMAINS", "simcorp.example.com").split(",")
                        if d.strip())

# Rows the connector need not store: its change scan skips them (team/connector.py SKIP_SUBTYPES_BASE), while a
# channel read keeps a join or leave as the start of a burst (_detect_bursts). Either is fine; a tombstone is never
# held (it is no message).
OPTIONAL_SUBTYPES = frozenset({
    "channel_join", "channel_leave", "channel_archive", "channel_unarchive", "channel_name", "channel_purpose",
    "channel_topic", "group_join", "group_leave", "group_archive", "group_unarchive", "group_name", "group_purpose",
    "group_topic", "file_comment", "pinned_item", "unpinned_item", "reminder_add", "reminder_delete",
    "slackbot_response",
})
TOMBSTONE = "tombstone"
API_TYPES = frozenset({"public_channel", "private_channel"})
# Known PipesHub bug: a member deactivated in Slack keeps every private channel they are still listed in, when they
# have a PipesHub account. team/connector.py:1084-1085 leaves deactivated users out of user_id_to_email_cache, but
# _build_user_id_caches (team/connector.py:1160) adds them back, because the AppUser it reads is the PipesHub User
# (neo4j_provider.py get_app_users), whose isActive is the PipesHub account's, not Slack's; _channel_permissions
# (team/connector.py:1647-1656) then grants every cached member of a private channel.
DEACTIVATED_MEMBER = "F-DEACTIVATED-MEMBER"


def succeeded(outcome: str | None) -> bool:
    return str(outcome).lower() == "succeeded"


def fault(method_name: str, effect: dict[str, Any] | None = None, query: str | None = None,
          **trigger: float) -> dict[str, Any]:
    """A simulator fault rule on one Web API method (``conversations.history``); ``query`` is searched in the
    query string and the form body, so ``(^|&)channel=C0000003(&|$)`` aims it at one channel."""
    rule: dict[str, Any] = {"match": {"path_regex": rf"^/api/{method_name.replace('.', r'\.')}$"},
                            "effect": effect or {"type": "status", "code": 503}}
    if query:
        rule["match"]["query_regex"] = query
    if trigger:
        rule["trigger"] = trigger
    return rule


def us(ts: str | float | None) -> int:
    """A Slack ts in microseconds: the exact order Slack keeps."""
    sec, _, frac = str(ts or "0").partition(".")
    return int(sec) * 1_000_000 + int((frac[:6] or "0").ljust(6, "0"))


def channel_filter(operator: str, channel_ids: Iterable[str]) -> dict[str, Any]:
    return {"channel_ids": {"operator": operator, "value": sorted(channel_ids), "type": "list"}}


def types_filter(types: Iterable[str]) -> dict[str, Any]:
    return {"channel_types": {"operator": "in", "value": sorted(types), "type": "multiselect"}}


def window_filter(start_s: float) -> dict[str, Any]:
    return {"sync_window": {"operator": "is_after", "type": "datetime",
                            "value": {"start": int(start_s * 1000), "end": None}}}


def indexing(**flags: bool) -> dict[str, Any]:
    return {k: {"operator": "is", "type": "boolean", "value": v} for k, v in flags.items()}


# ---- what the sync should hold ---------------------------------------------------------------------------------


@dataclass
class Scope:
    """What one connector's filters let through."""

    include: set[str] | None = None
    exclude: set[str] = field(default_factory=set)
    types: set[str] = field(default_factory=lambda: set(API_TYPES))
    oldest_s: float | None = None  # None: the connector's default, the last 30 days

    def oldest_us(self) -> int:
        return int((self.oldest_s if self.oldest_s is not None else time.time() - 30 * 86400) * 1_000_000)

    def channel_in(self, cid: str, kind: str) -> bool:
        return (kind in self.types and cid not in self.exclude
                and (self.include is None or cid in self.include))


@dataclass
class Source:
    """The bot's reading of the channels in scope. A place is ``(channel,)`` or ``(channel, thread_ts)``."""

    units: dict[tuple[str, ...], set[int]]  # the message ts (us) the connector should hold, per place
    # Messages a place may hold or not: a reply broadcast to the channel shows in the channel too.
    optional: dict[tuple[str, ...], set[int]]
    files: dict[str, set[str]]  # file id -> channels in scope whose live messages carry it
    channels: set[str]


def place_of(record: dict[str, Any]) -> tuple[str, ...]:
    """The conversation a record belongs to, from its external id (common/bursts.py)."""
    ext = str(record["externalRecordId"])
    if ext.startswith("thread_burst_"):
        channel, thread_ts, _first = ext[len("thread_burst_"):].split("_", 2)
        return channel, thread_ts
    return (str(record.get("externalGroupId") or ""),)


def compare(source: Source, expected: dict[str, Any], records: list[dict[str, Any]],
            opened: dict[tuple[str, str], int]) -> list[dict[str, Any]]:
    """Every difference between the source, the oracle and what PipesHub holds and lets each person open. A record
    a full sync unlinked holds nothing; it is STALE only if someone still opens it."""
    problems: list[dict[str, Any]] = []
    for r in records:
        if not r.get("linked", True) and any(s == 200 for (_, rid), s in opened.items() if rid == r["id"]):
            problems.append({"type": "STALE", "record": r["recordName"], "id": r["externalRecordId"],
                             "why": "unlinked by a full sync, yet someone opens it"})
    records = [r for r in records if r.get("linked", True)]
    by_ext: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    spans: dict[tuple[str, ...], list[tuple[int, int, dict[str, Any]]]] = defaultdict(list)
    for r in records:
        by_ext[(r["recordType"], r["externalRecordId"])].append(r)
        if r["recordType"] == "MESSAGE":
            start, end = us(r.get("startTs") or r["externalRecordId"].rsplit("_", 1)[-1]), us(r.get("endTs") or 0)
            spans[place_of(r)].append((start, max(start, end), r))
    for (kind, ext), rs in by_ext.items():
        if len(rs) > 1:
            problems.append({"type": "DUPLICATE", "kind": kind, "id": ext, "records": len(rs)})

    stale: set[str] = set()
    for place, units in source.units.items():
        for ts in units:
            holders = [r for s, e, r in spans.get(place, []) if s <= ts <= e]
            if place[1:] == () and not holders:  # a thread parent may be held by its thread's records instead
                holders = [r for s, e, r in spans.get((place[0], fmt(ts)), []) if s <= ts <= e]
            if not holders:
                problems.append({"type": "MISSING", "place": "/".join(place), "ts": fmt(ts)})
            elif len(holders) > 1:
                problems.append({"type": "DUPLICATE", "place": "/".join(place), "ts": fmt(ts),
                                 "records": [h["externalRecordId"] for h in holders]})
    for place, rows in spans.items():
        live = source.units.get(place, set()) | source.optional.get(place, set())
        if len(place) == 2:  # a thread's records may start at its parent
            live = live | source.units.get(place[:1], set())
        for s, e, r in rows:
            if s not in live or e not in live:
                stale.add(r["id"])
                problems.append({"type": "STALE", "record": r["recordName"], "id": r["externalRecordId"],
                                 "why": "outside the sync's scope" if place[0] not in source.channels
                                 else "starts or ends at a message that is gone"})
    for fid, channels in source.files.items():
        if channels and ("FILE", fid) not in by_ext:
            problems.append({"type": "MISSING", "file": fid, "channels": sorted(channels)})
    for (kind, ext), rs in by_ext.items():
        if kind == "FILE" and not source.files.get(ext):
            stale.update(r["id"] for r in rs)
            problems.append({"type": "STALE", "file": ext, "record": rs[0]["recordName"]})

    users = {u["email"].lower(): u for u in expected["users"].values()}
    persons = sorted({email for email, _ in opened})
    for r in records:
        if r["recordType"] == "FILE":
            # Readers of a synced conversation that carries it: a share in a DM or a channel the bot cannot read
            # is out of the connector's reach.
            carriers = source.files.get(r["externalRecordId"], set())
            readers = {e for e, u in users.items() if carriers & set(u["channels"])}
        else:
            readers = {e for e, u in users.items() if place_of(r)[0] in u["channels"]}
        for email in persons:
            status = opened.get((email, r["id"]))
            if status is None:
                continue
            if status != 200 and status not in NO_ACCESS_STATUSES:
                problems.append({"type": "UNSETTLED", "user": email, "record": r["recordName"], "status": status})
            elif r["id"] in stale:
                continue  # reported once above
            elif status == 200 and email not in readers:
                leak = {"type": "LEAK", "user": email, "record": r["recordName"], "kind": r["recordType"],
                        "place": "/".join(place_of(r))}
                u = users.get(email)
                if u and not u["active"] and expected["channels"][place_of(r)[0]]["type"] == "private_channel":
                    leak["known"] = DEACTIVATED_MEMBER
                problems.append(leak)
            elif status != 200 and email in readers:
                problems.append({"type": "DENIED", "user": email, "record": r["recordName"], "kind": r["recordType"],
                                 "place": "/".join(place_of(r)), "status": status})
    return problems


def fmt(ts_us: int) -> str:
    return f"{ts_us // 1_000_000}.{ts_us % 1_000_000:06d}"


def access_table(source: Source, expected: dict[str, Any], records: list[dict[str, Any]],
                 opened: dict[tuple[str, str], int]) -> list[str]:
    """Per person: conversations, message records, thread records and files they open, against what they should."""
    users = {u["email"].lower(): u for u in expected["users"].values()}
    lines = [f"{'person':42} {'kind':12} channels  messages  threads   files    (opened/expected)"]
    for email in sorted({e for e, _ in opened}):
        u = users.get(email)
        got: Counter[str] = Counter()
        want: Counter[str] = Counter()
        chans_got, chans_want = set(), set()
        for r in records:
            place = place_of(r)
            kind = "files" if r["recordType"] == "FILE" else "threads" if len(place) == 2 else "messages"
            may = bool(u) and bool(source.files.get(r["externalRecordId"], set()) & set(u["channels"]) if kind == "files"
                                   else place[0] in u["channels"])
            can = opened.get((email, r["id"])) == 200
            got[kind] += can
            want[kind] += may
            if can:
                chans_got.add(place[0])
            if may:
                chans_want.add(place[0])
        who = "none" if not u else "token-view" if "id" in u else "inactive" if not u["active"] else \
            f"{u['guest']}-guest" if u["guest"] else "admin" if u["admin"] else "member"
        lines.append(f"{email:42} {who:12} " + "  ".join(
            f"{a}/{b}".ljust(8) for a, b in ((len(chans_got), len(chans_want)), (got['messages'], want['messages']),
                                             (got['threads'], want['threads']), (got['files'], want['files']))))
    return lines


# ---- the simulator -------------------------------------------------------------------------------------------


class SlackSim:
    """The simulator's control API (``/_sim/...``, never faulted) and the bot's view of the workspace."""

    def __init__(self, base_url: str, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = requests.Session()

    def call(self, method: str, path: str, body: object = None) -> Any:
        resp = self.http.request(method, f"{self.base_url}{path}", json=body, timeout=self.timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"simulator {method} {path}: HTTP {resp.status_code} {resp.text[:500]}")
        return resp.json()

    def reset(self) -> None:
        self.call("DELETE", "/_sim/faults")
        self.call("POST", "/_sim/reset")
        self.call("POST", "/_sim/calls/reset")

    def expected(self) -> dict[str, Any]:
        return self.call("GET", "/_sim/slack/expected")

    def api(self, name: str, **params: Any) -> dict[str, Any]:
        """A Web API call as the bot, as the connector makes it (form POST)."""
        resp = self.http.post(f"{self.base_url}/api/{name}", data=params, timeout=self.timeout,
                              headers={"Authorization": f"Bearer {BOT_TOKEN}"})
        body = resp.json()
        if resp.status_code != 200 or not body.get("ok"):
            raise RuntimeError(f"simulator {name} {params}: HTTP {resp.status_code} {str(body)[:300]}")
        return body

    def _pages(self, name: str, key: str, **params: Any) -> list[dict[str, Any]]:
        rows, cursor = [], ""
        while True:
            body = self.api(name, limit=999, **params, **({"cursor": cursor} if cursor else {}))
            rows += body.get(key, [])
            cursor = (body.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                return rows

    def source(self, scope: Scope) -> Source:
        """What a sync with the bot token and these filters should hold."""
        expected = self.expected()
        units: dict[tuple[str, ...], set[int]] = defaultdict(set)
        optional: dict[tuple[str, ...], set[int]] = defaultdict(set)
        channels: set[str] = set()
        oldest = scope.oldest_us()
        for cid in expected["bot"]["channels"]:
            ch = expected["channels"][cid]
            if not scope.channel_in(cid, ch["type"]):
                continue
            channels.add(cid)
            for m in self._pages("conversations.history", "messages", channel=cid):
                ts = us(m["ts"])
                if m.get("reply_count") and m.get("thread_ts") == m["ts"]:
                    for rep in self._pages("conversations.replies", "messages", channel=cid, ts=m["ts"]):
                        if rep["ts"] != m["ts"] and rep.get("subtype") != TOMBSTONE and us(rep["ts"]) >= oldest:
                            units[(cid, m["ts"])].add(us(rep["ts"]))
                reply = m.get("thread_ts") not in (None, m["ts"])  # a reply broadcast to the channel
                if m.get("subtype") != TOMBSTONE and ts >= oldest:
                    (optional if reply or m.get("subtype") in OPTIONAL_SUBTYPES else units)[(cid,)].add(ts)
        files: dict[str, set[str]] = defaultdict(set)
        for cid in channels:
            for fid in expected["channels"][cid].get("files", []):
                files[fid].add(cid)
        return Source(units=dict(units), optional=dict(optional), files=dict(files), channels=channels)


# ---- one test's connector -------------------------------------------------------------------------------------


class _Patient:
    """The PipesHub client, asking again when the API's own rate limit answers 429 (a busy shared stack): a 429 means
    the call did nothing."""

    def __init__(self, client: PipeshubClient) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            for _ in range(40):
                try:
                    return attr(*args, **kwargs)
                except PipeshubClientError as exc:
                    if "HTTP 429" not in str(exc):
                        raise
                    time.sleep(5)
            return attr(*args, **kwargs)
        return call


class SlackWorld:
    def __init__(self, sim: SlackSim, client: PipeshubClient, graph_provider: GraphProviderProtocol,
                 people: dict[str, SecondUser]) -> None:
        self.sim = sim
        self.client = _Patient(client)
        self.graph = graph_provider
        self.people = people
        self.connector_id: str | None = None
        self.scope = Scope()
        self._fault_rules: list[dict[str, Any]] = []

    # ---- set-up ---------------------------------------------------------------------------------------

    async def start(self, *, sync: dict[str, Any] | None = None, index: dict[str, Any] | None = None,
                    scope: Scope | None = None, enable: bool = True, reset: bool = True,
                    token: str = BOT_TOKEN) -> str | None:
        """Reset the workspace, create a connector with these sync and indexing filters, and run its first sync."""
        if reset:
            self.sim.reset()
        self.scope = scope or Scope()
        config = {"auth": {"apiToken": token}}
        made = self.client.create_connector(connector_type=CONNECTOR_TYPE,
                                            instance_name=f"slack-sim-{uuid.uuid4().hex[:8]}",
                                            scope="team", config=config, auth_type="API_TOKEN")
        assert made.connector_id, "Connector must have a valid ID"
        self.connector_id = made.connector_id
        filters = {**({"sync": {"values": sync}} if sync else {}), **({"indexing": {"values": index}} if index else {})}
        if filters:
            self.client.update_connector_filters_sync_config(self.connector_id, filters=filters)
        if not enable:
            return None
        return await self.enable()

    async def enable(self) -> str | None:
        self.sim.call("POST", "/_sim/calls/reset")
        outcome = await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))
        assert self.sim.call("GET", "/_sim/calls")["total"] > 0, (
            f"the connector never called the simulator (sync outcome {outcome}): is slack.com routed to it?")
        return outcome

    async def refilter(self, scope: Scope, *, sync: dict[str, Any] | None = None,
                       index: dict[str, Any] | None = None) -> str | None:
        """Change the filters as the admin does: stop the connector, save them, start it again."""
        await self._wait_idle()
        self.client.toggle_sync(self.connector_id, enable=False)
        filters = {**({"sync": {"values": sync}} if sync else {}), **({"indexing": {"values": index}} if index else {})}
        self.client.update_connector_filters_sync_config(self.connector_id, filters=filters)
        self.scope = scope
        return await self._run(lambda: self.client.toggle_sync(self.connector_id, enable=True))

    def remove_connector(self) -> None:
        if os.getenv("SLACK_SIM_KEEP_CONNECTOR") == "1":
            logger.warning("Keeping connector %s for inspection", self.connector_id)
            return
        try:
            self.sim.call("DELETE", "/_sim/faults")
        except (requests.RequestException, RuntimeError):
            logger.exception("Could not clear the simulator's faults")
        if not self.connector_id:
            return
        for action in (lambda: self.client.toggle_sync(self.connector_id, enable=False),
                       lambda: self.client.delete_connector(self.connector_id)):
            try:
                action()
            except (PipeshubClientError, requests.RequestException):
                logger.exception("Teardown of connector %s failed", self.connector_id)

    # ---- the source -----------------------------------------------------------------------------------

    def ops(self, *ops: dict[str, Any]) -> list[dict[str, Any]]:
        """Apply changes to the workspace (connsim sources/slack/ops.py); a post's result carries its ``ts`` in us."""
        return self.sim.call("POST", "/_sim/slack/ops", list(ops))["applied"]

    def edit(self, channel: str, ts: str, text: str) -> None:
        """Its author edits a message (chat.update with their user token)."""
        author = next(m for m in self.sim._pages("conversations.history", "messages", channel=channel,
                                                   oldest=ts, inclusive="true") if m["ts"] == ts)["user"]
        resp = self.sim.http.post(f"{self.sim.base_url}/api/chat.update", data={"channel": channel, "ts": ts, "text": text},
                                  headers={"Authorization": f"Bearer xoxp-{author}"}, timeout=self.sim.timeout)
        assert resp.json().get("ok"), f"chat.update {channel} {ts}: {resp.text[:300]}"

    async def holder(self, channel: str, ts: str) -> dict[str, Any]:
        """The live channel record that holds this message."""
        t = us(ts)
        return next(r for r in await self.records() if r["recordType"] == "MESSAGE" and place_of(r) == (channel,)
                    and us(r.get("startTs")) <= t <= us(r.get("endTs") or r.get("startTs")))

    def mint_bot_token(self) -> str:
        """A bot token of its own, which the simulator can revoke (the fixed test token cannot be)."""
        return self.sim.call("POST", "/_sim/slack/token", {"user": "bot", "expires_in": None})["access_token"]

    async def holdings(self) -> dict[str, set[str]]:
        """Per probed person, the records they open."""
        records = await self.records()
        opened = await self.opened(records)
        out: dict[str, set[str]] = {email: set() for email in self.people}
        for (email, rid), status in opened.items():
            if status == 200:
                out[email].add(rid)
        return out

    async def assert_nothing_lost(self, before: dict[str, set[str]], label: str) -> None:
        """No probed person lost a record they opened before."""
        after = await self.holdings()
        lost = {e: len(before[e] - after.get(e, set())) for e in before if before[e] - after.get(e, set())}
        assert not lost, f"{label}: people lost records they opened before: {lost}"

    def faults(self, *rules: dict[str, Any]) -> None:
        self.sim.call("DELETE", "/_sim/faults")
        self.sim.call("PUT", "/_sim/faults", {"enabled": True, "rules": list(rules)})
        self._fault_rules = list(rules)

    def clear_faults(self) -> None:
        """Remove the faults, failing when none fired: a test whose fault the connector never reached proves nothing."""
        fired = self.sim.call("GET", "/_sim/faults/log")
        rules, self._fault_rules = self._fault_rules, []
        self.sim.call("DELETE", "/_sim/faults")
        assert not rules or fired, f"no injected fault fired, so the test proves nothing: {rules}"

    # ---- PipesHub -------------------------------------------------------------------------------------

    def _connector(self) -> dict[str, Any]:
        return self.client.get_connector(self.connector_id)

    async def _wait_idle(self) -> None:
        running = {AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, AppStatus.QUEUED.value}
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while self._connector().get("status") in running:
            assert time.monotonic() < deadline, f"connector {self.connector_id} never went idle"
            await asyncio.sleep(SYNC_POLL_SEC)

    async def _run(self, trigger: Callable[[], Any]) -> str | None:
        """Trigger a run and wait for the product to record its end; return the outcome it recorded."""
        await self._wait_idle()
        before = self._connector().get("lastSyncFinishedAtTimestamp") or 0
        trigger()
        deadline = time.monotonic() + SYNC_TIMEOUT_SEC
        while True:
            doc = self._connector()
            if (doc.get("lastSyncFinishedAtTimestamp") or 0) > before and doc.get("status") == AppStatus.IDLE.value:
                logger.info("Sync of %s ended: %s", self.connector_id, doc.get("lastSyncOutcome"))
                return doc.get("lastSyncOutcome")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no sync of connector {self.connector_id} ended within {SYNC_TIMEOUT_SEC}s")
            await asyncio.sleep(SYNC_POLL_SEC)

    async def sync(self, *, full: bool = False) -> str | None:
        return await self._run(lambda: self.client.resync_connector(self.connector_id, full_sync=full))

    async def records(self, *, linked_only: bool = True) -> list[dict[str, Any]]:
        """The connector's records. A full sync unlinks what it did not see (removes its edges, keeps the node:
        IGraphDBProvider.unlink_nodes_missed_by_full_sync); those are left out unless ``linked_only`` is False."""
        params = {"c": self.connector_id}
        if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
            rows = await self.graph.execute_query(
                "FOR r IN records FILTER r.connectorId == @c LET m = DOCUMENT(CONCAT('messages/', r._key)) "
                "RETURN {id: r._key, externalRecordId: r.externalRecordId, externalGroupId: r.externalGroupId, "
                "recordType: r.recordType, recordName: r.recordName, isDeleted: r.isDeleted, "
                "indexingStatus: r.indexingStatus, externalRevisionId: r.externalRevisionId, startTs: m.startTs, "
                "endTs: m.endTs, linked: LENGTH(FOR e IN belongsTo FILTER e._from == r._id LIMIT 1 RETURN 1) > 0}",
                bind_vars=params)
        else:
            rows = await self.graph.client.execute_query(
                "MATCH (r:Record {connectorId: $c}) OPTIONAL MATCH (r)-[:IS_OF_TYPE]->(m:Message) "
                "RETURN r.id AS id, r.externalRecordId AS externalRecordId, r.externalGroupId AS externalGroupId, "
                "r.recordType AS recordType, r.recordName AS recordName, r.isDeleted AS isDeleted, "
                "r.indexingStatus AS indexingStatus, r.externalRevisionId AS externalRevisionId, m.startTs AS startTs, "
                "m.endTs AS endTs, EXISTS { (r)-[:BELONGS_TO]->() } AS linked", params)
        return [r for r in rows or [] if not r.get("isDeleted") and (r.get("linked") or not linked_only)]

    async def opened(self, records: Iterable[dict[str, Any]]) -> dict[tuple[str, str], int]:
        """Every probed person opens every record: (email, record id) -> HTTP status."""
        gate = asyncio.Semaphore(OPEN_CONCURRENCY)

        async def one(email: str, user: SecondUser, record_id: str) -> tuple[tuple[str, str], int]:
            async with gate:
                for _ in range(10):  # the API's own rate limit answers 429: wait and ask again
                    status = await asyncio.to_thread(record_access_status, user, record_id)
                    if status != 429:
                        break
                    await asyncio.sleep(3)
                return (email, record_id), status

        pairs = [(email, user, r["id"]) for r in records for email, user in self.people.items()]
        return dict(await asyncio.gather(*(one(*pair) for pair in pairs)))

    # ---- the comparison --------------------------------------------------------------------------------

    async def differences(self) -> tuple[list[dict[str, Any]], list[str]]:
        source = self.sim.source(self.scope)
        expected = self.sim.expected()
        # The PipesHub user who set the connector up holds the bot token, so when the workspace does not list them
        # they are given the token's view (connector_service.py authenticator_gets_token_view), and told so.
        admin = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").strip().lower()
        if admin and admin not in {u["email"].lower() for u in expected["users"].values()}:
            expected["users"]["authenticator"] = {**expected["bot"], "email": admin, "admin": False}
        records = await self.records(linked_only=False)
        opened = await self.opened(records)
        linked = [r for r in records if r.get("linked", True)]
        return compare(source, expected, records, opened), access_table(source, expected, linked, opened)

    async def assert_matches_source(self, label: str, *, known: bool = False) -> None:
        """Every probed person opens exactly what Slack lets them read, and nothing in scope is missing, stale or
        held twice. A difference a known bug explains is logged and let through, unless ``known``: the test about
        that bug sets it, and is a strict xfail."""
        deadline = time.monotonic() + SETTLE_TIMEOUT_SEC
        while True:
            found, table = await self.differences()
            problems = [p for p in found if known or "known" not in p]
            if not problems or time.monotonic() >= deadline:
                break
            await asyncio.sleep(SETTLE_POLL_SEC)
        logger.info("%s, per person:\n%s", label, "\n".join(table))
        if tolerated := Counter(p["known"] for p in found if "known" in p and p not in problems):
            logger.warning("%s: differences of known bugs let through: %s", label, dict(tolerated))
        if problems:
            logger.error("%s: %d difference(s): %s", label, len(problems), problems[:40])
        assert not problems, (
            f"{label}: PipesHub differs from Slack in {len(problems)} way(s) "
            f"({dict(Counter(p['type'] for p in problems))}): {problems[:25]}"
        )

    async def record_ids(self) -> dict[tuple[str, str], str]:
        return {(r["recordType"], r["externalRecordId"]): r["id"] for r in await self.records()}


# ---- fixtures --------------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def slack_sim() -> SlackSim:
    url = os.getenv(SIM_URL_ENV, "").strip()
    if not url:
        source_unavailable("The Slack simulator this suite syncs from is not configured.", secrets=[SIM_URL_ENV])
    sim = SlackSim(url)
    try:
        sim.call("GET", "/_sim/health")
    except (requests.RequestException, RuntimeError) as exc:
        pytest.fail(f"{SIM_URL_ENV}={url} is set but the simulator does not answer: {exc}")
    return sim


def _known_logins() -> dict[str, str]:
    """``SLACK_SIM_LOGINS``: a file of ``email<TAB>password`` lines for people who already have a PipesHub login
    (a shared stack): they log in with it, and their password is never replaced."""
    path = os.getenv("SLACK_SIM_LOGINS", "").strip()
    if not path:
        return {}
    rows = (line.split("\t", 1) for line in open(path, encoding="utf-8").read().splitlines() if "\t" in line)
    return {email.strip().lower(): pw for email, pw in rows}


def _existing(client: PipeshubClient, email: str, password: str) -> SecondUser:
    graph_user = _wait_for_graph_user(client, email)
    token = log_in_with_password(client.base_url, email, password, client.timeout_seconds)
    return SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                      email=email, token=token, base_url=client.base_url, timeout=client.timeout_seconds)


@pytest.fixture(scope="session")
def slack_sim_people(slack_sim: SlackSim, pipeshub_client: PipeshubClient) -> dict[str, SecondUser]:
    """A logged-in PipesHub account for every person of the workspace the suite may make one for: the admin, full
    members, both kinds of guest and the deactivated user. Kept after the session, as the other simulator suites
    do: a deleted email cannot join the org again."""
    pipeshub_client._ensure_access_token()
    slack_sim.reset()
    known = _known_logins()
    people: dict[str, SecondUser] = {}
    for u in slack_sim.expected()["users"].values():
        email = u["email"].lower()
        if email in known:
            people[email] = _existing(pipeshub_client, email, known[email])
        elif email.rsplit("@", 1)[-1] in ACCOUNT_DOMAINS:
            people[email] = source_user_account(pipeshub_client, email, f"Slack sim {email.split('@')[0]}")
    # Two people Slack gives nothing: the PipesHub admin (no Slack account) and an org member Slack does not know.
    admin = os.getenv("PIPESHUB_TEST_USER_EMAIL", "").strip().lower()
    if admin and admin not in people:
        graph_user = _wait_for_graph_user(pipeshub_client, admin)
        people[admin] = SecondUser(user_id=str(graph_user.get("userId") or ""), graph_id=str(graph_user.get("id") or ""),
                                   email=admin, token=pipeshub_client._headers()["Authorization"].split(" ", 1)[1],
                                   base_url=pipeshub_client.base_url, timeout=pipeshub_client.timeout_seconds)
    outsider = f"slack-sim-outsider@{ACCOUNT_DOMAINS[0]}"
    people[outsider] = source_user_account(pipeshub_client, outsider, "Slack sim outsider")
    assert len(people) >= 5, f"too few people to probe: {sorted(people)}"
    return people


@pytest_asyncio.fixture(loop_scope="session")
async def slack_world(
    slack_sim: SlackSim,
    slack_sim_people: dict[str, SecondUser],
    pipeshub_client: PipeshubClient,
    graph_provider: GraphProviderProtocol,
) -> AsyncGenerator[SlackWorld, None]:
    world = SlackWorld(slack_sim, pipeshub_client, graph_provider, slack_sim_people)
    try:
        yield world
    finally:
        world.remove_connector()
