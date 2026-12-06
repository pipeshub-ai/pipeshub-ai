# pyright: ignore-file

"""``gmail_sim``: the Gmail Workspace connector against the Gmail simulator, person by person.

Extends the ``gmail_workspace`` suite (same simulator, same connector): that one checks the graph for two users,
this one checks what sixteen people can list and open (``connectors/gmail/gmail_sim_world.py``). Cases are listed
in ``connectors/gmail/GMAIL_SIM_ITS.md``. Each test loads its own Workspace and creates its own connector.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
import pytest_asyncio
from app.config.constants.arangodb import ProgressStatus
from connectors.gmail.gmail_env import WORKSPACE_VARS, workspace_env
from connectors.gmail.gmail_sim import GmailSim, workspace_app
from connectors.gmail.gmail_sim_world import (
    SourceWorld,
    admin_login,
    gmail_access,
    sim_accounts,
)
from connectors.google_drive_workspace.drive_sim_world import status_fault, succeeded
from helper.second_user import SecondUser
from helper.source_credentials import source_unavailable

pytestmark = [pytest.mark.integration, pytest.mark.gmail_sim, pytest.mark.asyncio(loop_scope="session")]

DAY_MS = 86_400_000
# Mailbox owners. admin is gmail_sim.env's; the rest get gsim-<key> addresses in the same domain.
MAILBOXES = ("alice", "bob", "carol", "dave", "erin", "frank", "grace", "heidi", "ivan", "judy", "nina")


def _address(env: Any, key: str) -> str:
    return env.admin_email if key == "admin" else f"gsim-{key}@{env.domain}"


def scenario(env: Any) -> dict[str, Any]:
    """erin is only a member of a group, nina has no mail, ivan is suspended, judy archived."""
    users = [{"key": "admin", "email": env.admin_email, "name": "Workspace Admin", "admin": True}]
    users += [{"key": k, "email": _address(env, k), "name": f"Gmail Sim {k.title()}"} for k in MAILBOXES]
    to = lambda key, sender, *rcpt, **more: {"key": key, "from": sender, "to": list(rcpt),
                                            "subject": f"IT {key}", **more}
    mail = [
        to("kickoff", "admin", "alice", days_ago=9, drive_links=["plan-doc"],
           attachments=[{"name": "plan.pdf", "mime": "application/pdf"}, {"name": "notes.txt", "mime": "text/plain"}]),
        to("reply", "alice", "admin", reply_to="kickoff", days_ago=8),
        to("team", "alice", "bob", days_ago=7, cc=["carol"], bcc=["dave"], subject="Übersicht 会議 \U0001f4ce",
           attachments=[{"name": "Übersicht 会議.pdf", "mime": "application/pdf"}]),
        to("blast", "ext:news@vendor.example", "frank", "grace", "heidi", days_ago=6,
           attachments=[{"name": "offer.pdf", "mime": "application/pdf"}]),
        to("self", "bob", "bob", days_ago=5),
        to("long", "carol", "dave", days_ago=4, subject="long " * 200),
        to("private-link", "admin", "heidi", days_ago=4, drive_links=["private-doc"]),
        to("old", "admin", "grace", days_ago=200),
        to("for-ivan", "admin", "ivan", days_ago=3),
        to("for-judy", "admin", "judy", days_ago=3),
        to("trashed", "admin", "alice", days_ago=2),
        to("spam", "ext:spam@junk.example", "alice", days_ago=2),
    ]
    return {
        "domain": env.domain,
        "users": users,
        "groups": [{"key": "team", "members": ["erin", "alice"]}],
        "drive_files": [{"key": "plan-doc", "name": "plan-doc.pdf", "owner": "admin", "readers": ["alice"]},
                        {"key": "private-doc", "name": "private-doc.pdf", "owner": "admin", "readers": []}],
        "mail": mail,
        "ops": [{"op": "trash", "user": "alice", "message": "trashed"},
                {"op": "spam", "user": "alice", "message": "spam"},
                {"op": "suspend_user", "user": "ivan"},
                {"op": "archive_user", "user": "judy"}],
        "app": workspace_app(env),
    }


class GmailWorld(SourceWorld):
    def __init__(self, sim: GmailSim, client: Any, graph: Any, people: dict[str, SecondUser], env: Any) -> None:
        super().__init__(sim, client, graph, people)
        self.env = env

    def email(self, key: str) -> str:
        return _address(self.env, key)

    async def start(self, *, filters: dict[str, Any] | None = None,
                    indexing: dict[str, bool] | None = None) -> str | None:
        values = {"enable_manual_sync": True, **(indexing or {})}
        config = {"auth": {"adminEmail": self.env.admin_email, "serviceAccountJson": self.env.service_account_json},
                  "filters": {"indexing": {"values": {k: {"operator": "is", "type": "boolean", "value": v}
                                                      for k, v in values.items()}},
                              **({"sync": {"values": filters}} if filters else {})}}
        instance = self.client.create_connector(connector_type="Gmail Workspace",
                                                instance_name=f"gmail-ws-sim-{uuid.uuid4().hex[:8]}", scope="team",
                                                config=config, auth_type="CUSTOM")
        self.connector_id = instance.connector_id
        return await self.enable()

    def access(self, *, keep: Any = None) -> dict[str, set[str]]:
        """The oracle per probed person. The org admin who created the connector is in no mailbox of the
        Workspace; the product links them to the connector's administrator account."""
        creator = next(iter(self.people))
        out = gmail_access(self.sim.expected(), [*self.people, self.env.admin_email], keep=keep)
        out[creator] = out[creator] | out[self.env.admin_email]
        return {e: out[e] for e in self.people}

    def msg(self, who: str, key: str) -> dict[str, Any]:
        return self.sim.message(self.email(who), key)


@pytest.fixture(scope="session")
def gmail_sim_env() -> Any:
    try:
        env = workspace_env()
    except ValueError as e:
        source_unavailable(f"The simulated Workspace is not configured: {e}", secrets=WORKSPACE_VARS)
    GmailSim().require_reachable()
    return env


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def gmail_sim_people(gmail_sim_env: Any, pipeshub_client: Any, users_client: Any,
                           graph_provider: Any) -> dict[str, SecondUser]:
    """The creator first, then 15 more: every mailbox owner, the Workspace admin, and two PipesHub users the
    Workspace does not know (one of them on the partner's side)."""
    env = gmail_sim_env
    emails = [_address(env, k) for k in ("admin", *MAILBOXES)]
    emails += [f"gsim-oscar@{env.domain}", "gsim-pat@partner.example"]
    admin = admin_login(pipeshub_client)
    return {admin.email: admin, **await sim_accounts(pipeshub_client, users_client, graph_provider, emails)}


@pytest_asyncio.fixture(loop_scope="session")
async def gmail_world(gmail_sim_env: Any, gmail_sim_people: dict[str, SecondUser], pipeshub_client: Any,
                      graph_provider: Any) -> AsyncGenerator[GmailWorld, None]:
    sim = GmailSim()
    sim.load(scenario(gmail_sim_env))
    world = GmailWorld(sim, pipeshub_client, graph_provider, gmail_sim_people, gmail_sim_env)
    try:
        yield world
    finally:
        world.remove_connector()
        sim.load(scenario(gmail_sim_env))


# ---- access ---------------------------------------------------------------------------------------------------


async def test_gmsim_ws_acc_001_first_sync_access(gmail_world: GmailWorld) -> None:
    w = gmail_world
    assert succeeded(await w.start())
    expected = w.access()
    await w.assert_people_see("first sync", expected)
    # Why PipesHub shows more items than Gmail has messages: attachments and linked Drive files, nothing else.
    alice = expected[w.email("alice")]
    messages = {m["id"] for m in w.sim.messages_of(w.email("alice"))
                if not set(m["labels"]) & {"TRASH", "SPAM"}}
    assert {i for i in alice if "~" not in i and not i.startswith("gdrive:")} == messages
    assert sum("~" in i for i in alice) == 3, "plan.pdf, notes.txt and the unicode attachment"
    assert sum(i.startswith("gdrive:") for i in alice) == 1, "the linked Drive file"
    for empty in ("erin", "nina", "ivan", "judy"):
        assert not expected[w.email(empty)], f"{empty} may open nothing"
    # files.get without "drive/v3/" is modelled from the simulator's sim/it-gmail; older ones log it.
    unmodeled = [u for u in w.sim.unmodeled() if not u["path"].startswith("/files/")]
    assert not unmodeled, unmodeled


# ---- incremental ------------------------------------------------------------------------------------------------


async def test_gmsim_ws_sync_001_mail_changes(gmail_world: GmailWorld) -> None:
    w = gmail_world
    await w.start()
    before = await w.record_ids()
    w.sim.ops(
        {"op": "deliver", "key": "new", "from": "alice", "to": ["bob", "erin"], "subject": "IT new",
         "attachments": [{"name": "new.pdf"}]},
        {"op": "deliver", "key": "more", "from": "bob", "to": ["alice"], "reply_to": "new", "subject": "Re: IT new"},
        {"op": "trash", "user": "alice", "message": "kickoff"},
        {"op": "spam", "user": "frank", "message": "blast"},
        {"op": "delete", "user": "carol", "message": "team"},
        {"op": "archive", "user": "grace", "message": "blast"},
    )
    assert succeeded(await w.sync())
    await w.assert_people_see("new, replied, trashed, spammed, deleted, archived", w.access())
    after = await w.record_ids()
    assert all(after[e] == i for e, i in before.items() if e in after), "unchanged items keep their record"

    w.sim.ops({"op": "untrash", "user": "alice", "message": "kickoff"},
              {"op": "label", "user": "frank", "message": "blast", "add": ["INBOX"], "remove": ["SPAM"]})
    await w.sync()
    await w.assert_people_see("restored from trash and spam", w.access())


async def test_gmsim_ws_sync_002_accounts_suspended_and_deleted(gmail_world: GmailWorld) -> None:
    w = gmail_world
    await w.start()
    w.sim.ops({"op": "suspend_user", "user": "alice"}, {"op": "archive_user", "user": "bob"},
              {"op": "delete_user", "user": "carol"}, {"op": "unsuspend_user", "user": "ivan"})
    await w.sync()
    # Records of a mailbox nobody may read stay until a full sync, so only people are compared.
    await w.assert_people_see("suspended, archived, deleted, reinstated", w.access(), exact_records=False)
    w.sim.ops({"op": "unsuspend_user", "user": "alice"})
    await w.sync()
    await w.assert_people_see("alice reinstated", w.access(), exact_records=False)


async def test_gmsim_ws_sync_003_full_resync(gmail_world: GmailWorld) -> None:
    w = gmail_world
    await w.start()
    before = await w.record_ids()
    w.sim.ops({"op": "deliver", "key": "backdated", "from": "admin", "to": ["nina"], "subject": "IT backdated",
               "days_ago": 100},
              {"op": "delete", "user": "bob", "message": "self"},
              {"op": "expire_history", "user": "bob"})
    assert succeeded(await w.sync(full=True))
    after = await w.record_ids()
    assert {e: i for e, i in after.items() if e in before} == {e: i for e, i in before.items() if e in after}
    assert w.msg("nina", "backdated")["id"] in after
    await w.assert_people_see("full resync", w.access(), exact_records=False)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "Known bug: a full resync leaves the record of a message deleted at the source in the graph, in no folder: "
    "it is unlinked before the mailbox read looks for records Gmail no longer lists"))
async def test_gmsim_ws_sync_006_full_resync_removes_deleted(gmail_world: GmailWorld) -> None:
    w = gmail_world
    await w.start()
    gone = w.msg("bob", "self")["id"]
    w.sim.ops({"op": "delete", "user": "bob", "message": "self"})
    assert succeeded(await w.sync(full=True))
    assert gone not in await w.external_ids()


async def test_gmsim_ws_sync_004_user_joins_pipeshub_later(gmail_world: GmailWorld, pipeshub_client: Any,
                                                       users_client: Any) -> None:
    """A mailbox of someone with no PipesHub account is not read; once they have one, the next sync reads it."""
    w = gmail_world
    key = f"late-{uuid.uuid4().hex[:6]}"
    late = f"gsim-{key}@{w.env.domain}"
    w.sim.ops({"op": "add_user", "key": key, "email": late},
              {"op": "deliver", "key": "for-late", "from": "admin", "to": [key], "subject": "IT for late",
               "days_ago": 30})
    await w.start()
    mid = w.sim.message(late, "for-late")["id"]
    assert mid not in await w.external_ids(), "no PipesHub account yet"
    w.people = {**w.people, **await sim_accounts(pipeshub_client, users_client, w.graph, [late])}
    await w.sync()
    await w.assert_people_see("a new PipesHub user", w.access())


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "Known bug: removing a message deletes the record of a Drive file it links although another message of the "
    "mailbox links it too (gmail_mailbox_sync.py _remove_message)"))
async def test_gmsim_ws_sync_005_drive_file_linked_twice(gmail_world: GmailWorld) -> None:
    w = gmail_world
    await w.start()
    w.sim.ops({"op": "deliver", "key": "again", "from": "admin", "to": ["alice"], "subject": "IT again",
               "drive_links": ["plan-doc"]})
    await w.sync()
    link = next(i for i in w.access()[w.email("alice")] if i.startswith("gdrive:"))
    parent = await w.graph.get_record_parent_external_id(w.connector_id, link)
    key = next(k for k in ("kickoff", "again") if w.msg("alice", k)["id"] == parent)
    w.sim.ops({"op": "delete", "user": "alice", "message": key})
    await w.sync()
    await w.assert_people_see("one of two messages linking a Drive file deleted", w.access())


# ---- sync filter ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("operator", "newer_than", "older_than"), [
    ("is_after", 90, None), ("is_before", None, 6.5), ("is_between", 7.5, 3.5)])
async def test_gmsim_ws_flt_001_received_date(gmail_world: GmailWorld, operator: str, newer_than: float | None,
                                              older_than: float | None) -> None:
    """The one sync filter, set on a connector that already holds everything, then cleared."""
    w = gmail_world
    await w.start()
    now = int(time.time() * 1000)
    start = int(now - newer_than * DAY_MS) if newer_than else None
    end = int(now - older_than * DAY_MS) if older_than else None
    await w.set_filters({"received_date": {"operator": operator, "type": "datetime",
                                           "value": {"start": start, "end": end}}})
    await w.enable()

    def keep(msg: dict[str, Any]) -> bool:
        # Gmail's query matches whole threads: a thread stays when any of its messages is in the window.
        thread = [m for m in oracle["messages"] if m["thread"] == msg["thread"] and m["owner"] == msg["owner"]]
        return any((start is None or m["internal_ms"] >= start) and (end is None or m["internal_ms"] < end)
                   for m in thread)

    oracle = w.sim.expected()
    await w.assert_people_see(f"received_date {operator}", w.access(keep=keep), exact_records=False)
    await w.set_filters({})
    await w.enable()


async def test_gmsim_ws_flt_002_new_connector_with_filter(gmail_world: GmailWorld) -> None:
    """A connector that starts with the filter never stores what is outside it."""
    w = gmail_world
    start = int(time.time() * 1000) - 90 * DAY_MS
    await w.start(filters={"received_date": {"operator": "is_after", "type": "datetime",
                                             "value": {"start": start, "end": None}}})
    await w.assert_people_see("first sync with a filter", w.access(keep=lambda m: m["internal_ms"] >= start))
    assert w.msg("grace", "old")["id"] not in await w.external_ids()


# ---- indexing ---------------------------------------------------------------------------------------------------


async def test_gmsim_ws_idx_001_manual_indexing(gmail_world: GmailWorld) -> None:
    w = gmail_world
    await w.start()
    records = await w.records()
    off = ProgressStatus.AUTO_INDEX_OFF.value
    assert records and {r["indexingStatus"] for r in records} == {off}
    w.sim.ops({"op": "deliver", "key": "manual", "from": "admin", "to": ["alice"], "subject": "IT manual"})
    await w.sync()
    new = w.msg("alice", "manual")["id"]
    assert next(r for r in await w.records() if r["externalRecordId"] == new)["indexingStatus"] == off
    w.index_as(w.email("alice"), (await w.record_ids())[new])
    await _eventually(w, lambda rs: rs[new]["indexingStatus"] != off, "indexed on demand")
    others = [r for r in await w.records() if r["externalRecordId"] != new]
    assert {r["indexingStatus"] for r in others} == {off}, "only the one asked for"


@pytest.mark.parametrize(("setting", "record_type"), [("mails", "MAIL"), ("attachments", "FILE")])
async def test_gmsim_ws_idx_002_excluded_type(gmail_world: GmailWorld, setting: str, record_type: str) -> None:
    w = gmail_world
    await w.start(indexing={"enable_manual_sync": False, setting: False})
    records = await w.records()
    off = ProgressStatus.AUTO_INDEX_OFF.value
    excluded = [r for r in records if r["recordType"] == record_type]
    included = [r for r in records if r["recordType"] != record_type]
    assert excluded and included
    assert {r["indexingStatus"] for r in excluded} == {off}
    assert off not in {r["indexingStatus"] for r in included}
    await w.assert_people_see(f"{setting} not indexed", w.access())


async def _eventually(w: GmailWorld, check: Any, what: str) -> None:
    from helper.graph_provider_utils import async_poll_until

    async def once() -> bool | None:
        return check({r["externalRecordId"]: r for r in await w.records()}) or None

    await async_poll_until(once, timeout=120, interval=3, description=what)


# ---- edges ------------------------------------------------------------------------------------------------------


async def test_gmsim_ws_edge_001_one_item_pages(gmail_world: GmailWorld) -> None:
    w = gmail_world
    w.sim._call("PUT", "/_sim/gmail/behaviours",
                {"threads_page_size": 1, "directory_page_size": 1, "history_page_size": 1})
    assert succeeded(await w.start())
    await w.assert_people_see("one item per page", w.access())
    w.sim.ops(*[{"op": "deliver", "key": f"p{i}", "from": "admin", "to": ["alice"], "subject": f"IT p{i}"}
                for i in range(5)])
    await w.sync()
    await w.assert_people_see("one history record per page", w.access())


async def test_gmsim_ws_edge_002_rate_limit_and_5xx(gmail_world: GmailWorld) -> None:
    w = gmail_world
    w.sim._call("PUT", "/_sim/faults", {"enabled": True, "rules": [
        status_fault(r"/threads/", 429, first_n=3), status_fault(r"/threads$", 503, first_n=2),
        status_fault(r"/token$", 500, method="POST", first_n=1)]})
    await w.start()
    assert w.sim._call("GET", "/_sim/faults/log"), "the faults fired"
    w.sim._call("DELETE", "/_sim/faults")
    await w.sync()
    await w.assert_people_see("after 429s and 5xx", w.access())


async def test_gmsim_ws_edge_003_one_mailbox_down(gmail_world: GmailWorld) -> None:
    """A mailbox that cannot be read keeps what it has, the others sync, and the next run catches it up."""
    w = gmail_world
    await w.start()
    bob = w.msg("bob", "self")
    w.sim.ops({"op": "deliver", "key": "during", "from": "admin", "to": ["bob", "alice"], "subject": "IT during"})
    w.sim._call("PUT", "/_sim/faults", {"enabled": True, "rules": [
        status_fault(f"/users/(gsim-bob[^/]*|{bob['owner_id']})/", 503)]})
    outcome = await w.sync(full=True)
    assert w.sim._call("GET", "/_sim/faults/log"), "the fault fired"
    ids = await w.external_ids()
    assert bob["id"] in ids, "an unreadable mailbox loses nothing"
    assert w.msg("alice", "during")["id"] in ids, "the other mailboxes sync"
    assert not succeeded(outcome), f"a run that skipped a mailbox does not report success: {outcome}"
    w.sim._call("DELETE", "/_sim/faults")
    await w.sync()
    await w.assert_people_see("the mailbox is readable again", w.access())


async def test_gmsim_ws_edge_004_access_token_expired(gmail_world: GmailWorld) -> None:
    """401 part-way through a mailbox, as for an access token that ran out: a new one is fetched."""
    w = gmail_world
    w.sim._call("PUT", "/_sim/faults", {"enabled": True, "rules": [
        status_fault(r"/threads/", 401, after_n=3, max_times=2)]})
    await w.start()
    assert w.sim._call("GET", "/_sim/faults/log"), "the fault fired"
    w.sim._call("DELETE", "/_sim/faults")
    await w.sync()
    await w.assert_people_see("after expired access tokens", w.access())


async def test_gmsim_ws_edge_005_renamed_address(gmail_world: GmailWorld, pipeshub_client: Any,
                                             users_client: Any) -> None:
    """A renamed Workspace address: the PipesHub account on the old address no longer matches anyone, so it
    loses the mail; an account on the new address gets it."""
    w = gmail_world
    await w.start()
    key = uuid.uuid4().hex[:6]
    old, new = w.email("dave"), f"gsim-david-{key}@{w.env.domain}"
    w.people = {**w.people, **await sim_accounts(pipeshub_client, users_client, w.graph, [new])}
    w.sim.ops({"op": "rename_user", "user": "dave", "email": new})
    await w.sync()
    expected = w.access()
    assert expected[new] and not expected[old]
    await w.assert_people_see("renamed address", expected, exact_records=False)
