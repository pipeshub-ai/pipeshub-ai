# pyright: ignore-file

"""
Outlook Personal on the Microsoft Graph simulator
=================================================

The signed-in mailbox is one simulated member's; the connector's creator is another ordinary PipesHub member
(personal_sim.py). The mailbox's owner has a PipesHub account too and must read nothing: the mail was connected by the
creator.

  TC-OLPSIM-001  First sync: the creator alone reads the mailbox (Deleted Items left out)
  TC-OLPSIM-002  Incremental: new mail with an attachment, an edit, a move, a delete, a permanent delete
  TC-OLPSIM-003  Full resync: same record ids, new mail picked up, deleted mail gone
  TC-OLPSIM-004  Sync filters changed after a sync (folders In, Not in), and a first sync with a received date
  TC-OLPSIM-005  Manual indexing, then one record indexed on demand
  TC-OLPSIM-006  503 and 429 on message deltas: nothing lost, nothing leaked
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


import pytest
from connectors.onedrive.graph_sim_world import GraphSim, date_filter, fault, graph_sim  # noqa: F401 - fixture
from connectors.personal_sim import (
    CREATOR,
    PersonalConnector,
    personal,  # noqa: F401 - fixture
    succeeded,
)
from helper.oauth_token_helper import inject_access_token

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session"), pytest.mark.outlook_sim, pytest.mark.outlook_personal_sim]


class Mailbox:
    def __init__(self, sim: GraphSim) -> None:
        sim.reset()
        self.sim = sim
        users = sorted(sim.users(), key=lambda u: u["email"])
        self.people = [u["email"] for u in users if u["email"].endswith((".example.com", ".example.org"))][:20]
        self.owner = next(u for u in users if u["active"] and u["user_type"] == "Member"
                          and len(sim.access(u["email"], "outlook_individual").get("outlook_individual_ids") or []) > 20)
        self.base = f"/v1.0/users/{self.owner['oid']}"
        self.people.append(self.owner["email"])

    def mail(self) -> dict[str, dict[str, Any]]:
        """The mailbox's mail a sync holds: what Graph lets the owner read, Deleted Items left out."""
        box = self.sim.mailbox(self.owner["oid"])
        own = set(self.sim.access(self.owner["email"], "outlook_individual").get("outlook_individual_ids") or [])
        return {i: m for i, m in box.items() if i in own and m["top"] != "Deleted Items"}

    def folder(self, name: str) -> str:
        return next(f["id"] for f in self.sim.pages(f"{self.base}/mailFolders", **{"$top": 100})
                    if f["displayName"] == name)

    def call(self, method: str, path: str, body: object = None) -> Any:
        resp = self.sim.graph(f"{self.base}{path}", method, body)
        assert resp.ok, f"Graph {method} {path}: HTTP {resp.status_code} {resp.text[:300]}"
        return resp.json() if resp.content else None

    def new_mail(self, subject: str, *, attachment: bool = False) -> str:
        message = self.call("POST", "/mailFolders/inbox/messages",
                            {"subject": subject, "body": {"contentType": "text", "content": f"Body of {subject}"}})
        if attachment:
            self.call("POST", f"/messages/{message['id']}/attachments", {
                "@odata.type": "#microsoft.graph.fileAttachment", "name": "notes.txt", "contentType": "text/plain", "contentBytes": "aGVsbG8="})
        return message["id"]


async def check(p: PersonalConnector, box: Mailbox, label: str, keep=lambda m: True, **kwargs: Any) -> None:
    want = {i for i, m in box.mail().items() if keep(m)}
    # Attachments are records of their own: those of a mail in scope belong, any other's must not be reachable.
    await p.assert_owner_only(label, want, allowed=lambda r: r["type"] == "FILE" and r["parent"] in want, **kwargs)


async def start(p: PersonalConnector, sim: GraphSim, *, sync=lambda _box: {}) -> Mailbox:
    box = Mailbox(sim)
    p.probe(box.people)
    client_id, secret = sim.app()
    app = p.oauth_app("Outlook Personal", {"clientId": client_id, "clientSecret": secret, "tenantId": sim.tenant()})
    p.create("Outlook Personal", {"oauthConfigId": app}, sync=sync(box))
    token = sim.call("POST", "/_sim/graph/identity/token", {"user": box.owner["email"], "client_id": client_id})
    inject_access_token(p.connector_id, token["access_token"])
    assert succeeded(await p.enable())
    return box


async def mails(p: PersonalConnector) -> dict[str, dict[str, Any]]:
    return {r["ext"]: r for r in await p.records() if r["type"] != "FILE"}


def in_folders(ids: list[str], operator: str = "in") -> dict[str, Any]:
    return {"folders": {"operator": operator, "type": "list", "value": ids}}


async def test_tc_olpsim_001_creator_only(personal: PersonalConnector, graph_sim: GraphSim) -> None:  # noqa: F811
    box = await start(personal, graph_sim)
    await check(personal, box, "first sync")
    one = next(iter((await mails(personal)).values()))
    assert personal.assert_hidden(one["id"])


async def test_tc_olpsim_002_incremental(personal: PersonalConnector, graph_sim: GraphSim) -> None:  # noqa: F811
    p = personal
    box = await start(p, graph_sim)
    before = await mails(p)
    moved, deleted, purged = sorted(i for i, m in box.mail().items() if m["top"] == "Inbox")[:3]
    new = box.new_mail("Added later ✓ ünïcode", attachment=True)
    moved = box.call("POST", f"/messages/{moved}/move", {"destinationId": "archive"})["id"]
    box.call("DELETE", f"/messages/{deleted}")
    box.call("POST", f"/messages/{purged}/permanentDelete")
    assert succeeded(await p.sync())
    await check(p, box, "after add, move and deletes", unlinked_ok=True)
    after = await mails(p)
    assert new in after and not {deleted, purged} & set(after)
    assert after[moved]["id"] == before[moved]["id"], "a moved mail got a new record"
    assert b"Body of Added later" in p.content(CREATOR, after[new]["id"]).content
    assert any(r["name"] == "notes.txt" for r in await p.records()), "the new mail's attachment is not synced"
    first = after[new]["id"]
    box.call("PATCH", f"/messages/{new}", {"subject": "Edited subject"})  # a draft: its subject may change
    assert succeeded(await p.sync())
    await check(p, box, "after the draft was edited", unlinked_ok=True)
    edited = (await mails(p))[new]
    assert edited["id"] == first and "Edited subject" in str(edited["name"]), edited


async def test_tc_olpsim_003_full_resync(personal: PersonalConnector, graph_sim: GraphSim) -> None:  # noqa: F811
    p = personal
    box = await start(p, graph_sim)
    before = await mails(p)
    gone = sorted(box.mail())[0]
    new = box.new_mail("Never seen")
    box.call("POST", f"/messages/{gone}/permanentDelete")
    assert succeeded(await p.sync(full=True))
    # A full resync unlinks what is gone and may keep its record; nobody may reach it.
    await check(p, box, "after a full resync", unlinked_ok=True)
    after = await mails(p)
    assert new in after
    if gone in after:
        assert p.open_status(CREATOR, after.pop(gone)["id"]) != 200, "the deleted mail still opens"
    changed = [e for e in set(before) & set(after) if before[e]["id"] != after[e]["id"]]
    assert not changed, f"a full resync changed record ids: {len(changed)}"


async def test_tc_olpsim_004_filters(personal: PersonalConnector, graph_sim: GraphSim) -> None:  # noqa: F811
    p = personal
    box = await start(p, graph_sim)
    inbox = box.folder("Inbox")
    assert succeeded(await p.change_filters(sync=in_folders([inbox])))
    await check(p, box, "Folders In [Inbox]", lambda m: m["top"] == "Inbox", unlinked_ok=True)
    assert succeeded(await p.change_filters(sync=in_folders([inbox], "not_in")))
    await check(p, box, "Folders Not in [Inbox]", lambda m: m["top"] != "Inbox", unlinked_ok=True)
    p.remove()
    times = sorted(m["received"] for m in box.mail().values() if m.get("received"))
    cut = times[len(times) // 2]
    cut_ms = int(datetime.fromisoformat(cut.replace("Z", "+00:00")).timestamp() * 1000)
    box = await start(p, graph_sim, sync=lambda _box: date_filter("received_date", after_ms=cut_ms))
    await check(p, box, "received after the middle mail", lambda m: (m.get("received") or "") >= cut)


async def test_tc_olpsim_005_manual_indexing(personal: PersonalConnector, graph_sim: GraphSim) -> None:  # noqa: F811
    await start(personal, graph_sim)
    await personal.assert_manual_indexing()


async def test_tc_olpsim_006_faults(personal: PersonalConnector, graph_sim: GraphSim) -> None:  # noqa: F811
    p = personal
    box = await start(p, graph_sim)
    held = set(await mails(p))
    new = box.new_mail("During faults")
    graph_sim.set_faults(fault(r"/messages/delta", 503, first_n=2), fault(r"/mailFolders$", 429, first_n=1))
    try:
        outcome = await p.sync()
        assert graph_sim.faults_fired(), "no fault was served"
    finally:
        graph_sim.clear_faults()
    assert held <= set(await mails(p)), f"records lost under faults (outcome {outcome})"
    assert succeeded(await p.sync())
    await check(p, box, "after the faults")
    assert new in await mails(p)
