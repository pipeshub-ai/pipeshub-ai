# pyright: ignore-file

"""
Notion Personal on the simulator
================================

The token reads what was shared with it in a workspace of members and guests; the connector's creator is an ordinary
PipesHub member who is not in that workspace (personal_sim.py). Notion Personal has no sync filters.

  TC-NPSIM-001  First sync: the creator alone reads; workspace members, a guest, people a page is shared with, the
                admin and strangers read nothing
  TC-NPSIM-002  Incremental: add, edit, rename, move, share a page with a member, trash, restore
  TC-NPSIM-003  Full resync: same record ids, a new page picked up, a trashed and an unshared one gone
  TC-NPSIM-004  Indexing settings: "Index Pages" off leaves pages unindexed and indexes the rest
  TC-NPSIM-005  Manual indexing, then one record indexed on demand
  TC-NPSIM-006  429 and 503 on search and block children: nothing lost, nothing leaked
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from connectors.notion.notion_sim_world import (  # noqa: F401 - notion_sim is a fixture
    NotionSim,
    notion_sim,
    paragraph,
    title_prop,
)
from connectors.personal_sim import (
    CREATOR,
    DOMAIN,
    NOT_INDEXED,
    PersonalConnector,
    personal,  # noqa: F401 - fixture
    succeeded,
)
from helper.oauth_token_helper import inject_access_token

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session"), pytest.mark.notion_sim, pytest.mark.notion_personal_sim]

PEOPLE = [f"psim-notion-{i:02d}@{DOMAIN}" for i in range(14)]
GUESTS = PEOPLE[12:]


class Workspace:
    """A tree shared with the connector's integration, one page it is not shared with, and tokens to change them."""

    def __init__(self, sim: NotionSim) -> None:
        self.sim = sim
        self.run = uuid.uuid4().hex[:8]
        for email in PEOPLE:
            sim.member(email, email.split("@")[0], guest=email in GUESTS)
        self.token = f"npsim-it-{self.run}"
        self.writer = f"npsim-all-{self.run}"
        oauth = sim.oauth_token()  # only a public integration may create workspace-level pages
        self.root, self.hidden = (sim.api(oauth, "POST", "/pages", {
            "parent": {"type": "workspace", "workspace": True},
            "properties": {"title": title_prop(f"{name} {self.run}")}})["id"] for name in ("Root", "Unshared"))
        self.all_id = sim.integration(f"writer {self.run}", self.writer, [self.root, self.hidden])
        self.child = self.page("Handbook ünïcödé 日本語", self.root)
        self.grandchild = self.page("Grandchild", self.child)
        self.other = self.page("Other", self.root)
        self.database = self.write("POST", "/databases", {
            "parent": {"type": "page_id", "page_id": self.root},
            "title": [{"type": "text", "text": {"content": "Tasks"}}],
            "initial_data_source": {"properties": {"Name": {"title": {}}}}})
        self.row = self.write("POST", "/pages", {
            "parent": {"data_source_id": self.database["data_sources"][0]["id"]},
            "properties": {"Name": title_prop("Row one")}})["id"]
        sim.set_access(self.child, grant=[PEOPLE[0], GUESTS[0]])
        self.integration = sim.integration(f"it {self.run}", self.token, [self.root])

    def write(self, method: str, path: str, body: object = None) -> Any:
        return self.sim.api(self.writer, method, path, body)

    def page(self, title: str, parent: str) -> str:
        return self.write("POST", "/pages", {"parent": {"page_id": parent}, "properties": {"title": title_prop(title)},
                                             "children": [paragraph(f"Body of {title}.")]})["id"]

    def want(self) -> set[str]:
        expected = self.sim.expected(self.integration)
        return {p["id"] for p in expected["pages"]} | {d["id"] for d in expected["data_sources"]}


async def check(p: PersonalConnector, ws: Workspace, label: str) -> None:
    # Databases and files hang off the pages as their own records: allowed, not required.
    await p.assert_owner_only(label, ws.want(),
                              allowed=lambda r: r["type"] == "FILE" or r["ext"] == ws.database["id"])


async def start(p: PersonalConnector, sim: NotionSim, *, indexing: dict | None = None) -> Workspace:
    ws = Workspace(sim)
    p.probe(PEOPLE)
    app = p.oauth_app("Notion Personal", {"clientId": "notion-sim-it", "clientSecret": "secret"})
    p.create("Notion Personal", {"oauthConfigId": app}, indexing=indexing)
    inject_access_token(p.connector_id, ws.token)
    assert succeeded(await p.enable())
    return ws


async def test_tc_npsim_001_creator_only(personal: PersonalConnector, notion_sim: NotionSim) -> None:  # noqa: F811
    ws = await start(personal, notion_sim)
    await check(personal, ws, "first sync")
    assert ws.hidden not in await personal.by_ext()
    page = (await personal.by_ext())[ws.child]
    assert "Body of Handbook".encode() in personal.assert_hidden(page["id"])


async def test_tc_npsim_002_incremental(personal: PersonalConnector, notion_sim: NotionSim) -> None:  # noqa: F811
    p = personal
    ws = await start(p, notion_sim)
    before = await p.by_ext()
    new = ws.page("Added later", ws.root)
    ws.write("PATCH", f"/blocks/{ws.child}/children", {"children": [paragraph("Second edition.")]})
    ws.write("PATCH", f"/pages/{ws.grandchild}", {"properties": {"title": title_prop("Renamed grandchild")}})
    ws.write("POST", f"/pages/{ws.other}/move", {"parent": {"page_id": ws.child}})
    notion_sim.set_access(ws.grandchild, grant=[PEOPLE[1]])
    assert succeeded(await p.sync())
    await check(p, ws, "after add, edit, rename, move and share")
    after = await p.by_ext()
    assert new in after
    assert after[ws.grandchild]["id"] == before[ws.grandchild]["id"], "a rename made a new record"
    assert "Renamed" in str(after[ws.grandchild]["name"])
    assert after[ws.other]["id"] == before[ws.other]["id"], "a move made a new record"
    assert b"Second edition." in p.content(CREATOR, after[ws.child]["id"]).content
    ws.write("PATCH", f"/pages/{new}", {"in_trash": True})
    assert succeeded(await p.sync())
    await check(p, ws, "after a page was trashed")
    ws.write("PATCH", f"/pages/{new}", {"in_trash": False})
    assert succeeded(await p.sync())
    await check(p, ws, "after it was restored")


async def test_tc_npsim_003_full_resync(personal: PersonalConnector, notion_sim: NotionSim) -> None:  # noqa: F811
    p = personal
    ws = await start(p, notion_sim)
    before = await p.by_ext()
    new = ws.page("Never seen", ws.root)
    ws.write("PATCH", f"/pages/{ws.grandchild}", {"in_trash": True})
    assert succeeded(await p.sync(full=True))
    await check(p, ws, "after a full resync")
    after = await p.by_ext()
    assert new in after and ws.grandchild not in after
    changed = [e for e in set(before) & set(after) if before[e]["id"] != after[e]["id"]]
    assert not changed, f"a full resync changed record ids: {changed}"
    notion_sim.share(ws.root, ws.integration, False)
    notion_sim.share(ws.child, ws.integration, True)
    assert succeeded(await p.sync(full=True))
    await check(p, ws, "after the integration was left with one subtree")


async def test_tc_npsim_004_pages_not_indexed(personal: PersonalConnector, notion_sim: NotionSim) -> None:  # noqa: F811
    ws = await start(personal, notion_sim, indexing={"pages": False})
    records = await personal.by_ext()
    pages = {ws.root, ws.child, ws.grandchild, ws.other}
    assert {records[e]["indexing"] for e in pages} == {NOT_INDEXED}, {e: records[e]["indexing"] for e in pages}
    rest = {e: r["indexing"] for e, r in records.items() if r["type"] != "WEBPAGE"}
    assert rest and NOT_INDEXED not in rest.values(), f"only pages were excluded from indexing: {rest}"
    await check(personal, ws, "with Index Pages off")


async def test_tc_npsim_005_manual_indexing(personal: PersonalConnector, notion_sim: NotionSim) -> None:  # noqa: F811
    await start(personal, notion_sim)
    await personal.assert_manual_indexing()


async def test_tc_npsim_006_faults(personal: PersonalConnector, notion_sim: NotionSim) -> None:  # noqa: F811
    p = personal
    ws = await start(p, notion_sim)
    held = set(await p.by_ext())
    new = ws.page("During faults", ws.root)
    notion_sim.add_faults(
        {"match": {"path_regex": r"^/v1/search"}, "effect": {"type": "status", "code": 429}, "trigger": {"first_n": 2}},
        {"match": {"path_regex": r"^/v1/blocks/"}, "effect": {"type": "status", "code": 503}, "trigger": {"first_n": 2}})
    outcome = await p.sync(full=True)
    assert notion_sim.clear_faults(), "no fault was served"
    assert held <= set(await p.by_ext()), f"records lost under faults (outcome {outcome})"
    assert succeeded(await p.sync())
    await check(p, ws, "after the faults")
    assert new in await p.by_ext()
