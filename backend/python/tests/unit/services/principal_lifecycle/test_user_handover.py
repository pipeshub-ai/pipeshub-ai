"""A restore inside the grace window gives back what the delete passed to the heir, unless the heir changed it."""

from __future__ import annotations

import pytest

from app.agents.agent_loop.skills.graph_store import transfer_skill_author
from app.services.principal_lifecycle.user_handover import (
    give_back_handover,
    handover_key,
    record_handover,
)
from app.services.principal_lifecycle.user_transfer import transfer_user_ownership
from tests.unit.services.principal_lifecycle.support import FakeGraph, FakeKv
from tests.unit.services.principal_lifecycle.test_user_transfer import (
    ORG,
    _with_teams,
    _world,
)

KEY = handover_key(ORG, "u1")


async def _delete(g: FakeGraph, kv: FakeKv) -> None:
    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "u1", heir_user_id="admin1", heir_key="hk", items=items)

    moved = await transfer_user_ownership(g, ORG, user_key="uk", user_id="u1", heir_user_id="admin1", record=record)
    await transfer_skill_author(g, ORG, ["uk", "u1"], moved.heir_key, record=record)


def _with_skill(g: FakeGraph) -> FakeGraph:
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk", updatedAtTimestamp=5)
    g.link("permission", "users", "uk", "agentSkills", "org-1_mine", role="OWNER")
    return g


async def test_restore_gives_back_everything_the_heir_left_alone() -> None:
    g, kv = _with_skill(_world()), FakeKv({})
    g.link("userAppRelation", "users", "uk", "apps", "kb-1")
    await _delete(g, kv)
    assert {i["id"] for i in kv.keys[KEY]["items"]} == {"kb-1", "kb-private", "ag-1", "ag-svc", "ag-bound", "tp-1", "org-1_mine"}
    assert g.edge("userAppRelation", "users", "uk", "apps", "kb-1") is None  # restored or not, no way in is left
    g.docs["apps"]["kb-1"]["updatedAtTimestamp"] += 1  # a sync ran
    held = g.docs["agentSkills"]["org-1_mine"]["updatedAtTimestamp"]
    assert held > 5  # the move to the heir was a new save

    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 7

    private = g.docs["apps"]["kb-private"]
    assert (private["createdBy"], private["name"], private["hideConnector"]) == ("u1", "Private", True)
    assert g.edge("permission", "users", "uk", "apps", "kb-private")["role"] == "OWNER"
    assert g.edge("permission", "users", "hk", "apps", "kb-private") is None
    assert g.docs["apps"]["kb-1"]["name"] == "U1-kb"
    assert g.docs["agentInstances"]["ag-svc"]["isActive"] is True  # switched off for the heir, back on for its owner
    assert all(g.docs["agentInstances"][k]["createdBy"] == "uk" for k in ("ag-1", "ag-svc", "ag-bound"))
    assert g.docs["agentTemplates"]["tp-1"]["createdBy"] == "uk"
    assert g.docs["agentSkills"]["org-1_mine"]["createdBy"] == "uk"
    assert g.docs["agentSkills"]["org-1_mine"]["updatedAtTimestamp"] > held  # and so is giving it back
    assert g.edge("permission", "users", "uk", "agentSkills", "org-1_mine")["role"] == "OWNER"
    assert KEY not in kv.keys


async def test_the_heir_keeps_only_the_access_they_had_before() -> None:
    g, kv = _with_skill(_world()), FakeKv({})
    g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    g.link("permission", "users", "hk", "agentInstances", "ag-1", role="WRITER")
    g.link("userAppRelation", "users", "hk", "apps", "kb-1", isExternalUser=True)  # a record in it was shared with them
    await _delete(g, kv)
    assert g.edge("permission", "users", "hk", "apps", "kb-1")["role"] == "OWNER"
    # A crash after the record redelivers the event: the heir is an owner by now, which must not become their old role.
    first = [{k: v for k, v in i.items() if k != "heirRole"} for i in kv.keys[KEY]["items"]]
    await record_handover(g, kv, ORG, "u1", heir_user_id="admin1", heir_key="hk", items=first)

    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 7

    left = {(coll, tk): props for (coll, _fc, fk, _tc, tk), props in g.edges.items() if fk == "hk"}
    assert left.keys() == {("permission", "kb-1"), ("permission", "ag-1"), ("userAppRelation", "kb-1")}
    assert (left["permission", "kb-1"]["role"], left["permission", "ag-1"]["role"]) == ("READER", "WRITER")
    assert g.edge("userAppRelation", "users", "uk", "apps", "kb-private") is not None


async def test_an_item_the_heir_changed_or_gave_away_stays() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.docs["apps"]["kb-1"]["name"] = "Taken over"
    g.docs["agentTemplates"]["tp-1"]["createdBy"] = "u2k"  # passed on

    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 4

    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1"
    assert g.edge("permission", "users", "hk", "apps", "kb-1")["role"] == "OWNER"
    assert g.docs["agentTemplates"]["tp-1"]["createdBy"] == "u2k"
    assert g.docs["apps"]["kb-private"]["createdBy"] == "u1"


async def test_nothing_moves_when_the_record_cannot_be_stored() -> None:
    g = _world()

    class Refusing(FakeKv):
        async def set_config(self, key: str, value: object, **_: object) -> bool:
            return False

    with pytest.raises(RuntimeError):
        await _delete(g, Refusing({}))
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"


async def test_a_redelivered_delete_keeps_what_the_first_run_recorded() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    await _delete(g, kv)  # finds nothing left to move
    assert len(kv.keys[KEY]["items"]) == 6


async def test_no_record_gives_back_nothing() -> None:
    g = _world()
    assert await give_back_handover(g, FakeKv({}), ORG, "u1", "uk") == 0
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"


async def test_a_restore_takes_the_teams_back_from_the_heir() -> None:
    g, kv = _with_teams(), FakeKv({})
    await _delete(g, kv)
    await _delete(g, kv)  # delivered again: the role the heir had before is still the recorded one
    g.edges[("permission", "users", "uk", "teams", "with-removed")]["role"] = "READER"  # changed since: the heir stays its owner

    await give_back_handover(g, kv, ORG, "u1", "uk")

    assert g.edge("permission", "users", "hk", "teams", "alone") is None
    assert g.edge("permission", "users", "hk", "teams", "joined")["role"] == "READER"
    assert g.edge("permission", "users", "hk", "teams", "with-removed")["role"] == "OWNER"
    assert g.edge("permission", "users", "uk", "teams", "alone")["role"] == "OWNER"


async def test_a_team_role_given_to_the_heir_since_stays() -> None:
    g, kv = _with_teams(), FakeKv({})
    await _delete(g, kv)
    g.edges[("permission", "users", "hk", "teams", "alone")]["updatedAtTimestamp"] += 1
    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.edge("permission", "users", "hk", "teams", "alone")["role"] == "OWNER"


async def test_a_team_passed_on_twice_comes_back_whoever_is_restored_first() -> None:
    g, kv = _with_teams(), FakeKv({})
    g.put("users", "jk", userId="admin2", email="a2@test.local")
    await _delete(g, kv)
    g.docs["users"]["uk"]["isActive"] = False

    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "admin1", heir_user_id="admin2", heir_key="jk", items=items)

    await transfer_user_ownership(g, ORG, user_key="hk", user_id="admin1", heir_user_id="admin2", record=record)
    g.docs["users"]["hk"]["isActive"] = False
    assert g.edge("permission", "users", "jk", "teams", "alone")["role"] == "OWNER"

    g.docs["users"]["uk"]["isActive"] = True
    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.edge("permission", "users", "jk", "teams", "alone")["role"] == "OWNER"
    g.docs["users"]["hk"]["isActive"] = True
    await give_back_handover(g, kv, ORG, "admin1", "hk")

    owners = {k[2] for k, e in g.edges.items() if k[3:] == ("teams", "alone") and e["role"] == "OWNER"}
    assert owners == {"uk"}


async def test_the_heir_keeps_a_team_nobody_else_active_owns() -> None:
    g, kv = _with_teams(), FakeKv({})
    await _delete(g, kv)
    g.docs["users"]["uk"]["isDisabled"] = True  # restored, and switched off
    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.edge("permission", "users", "hk", "teams", "alone")["role"] == "OWNER"


async def test_an_edit_of_the_team_just_before_the_give_back_stays() -> None:
    g, kv = _with_teams(), FakeKv({})
    await _delete(g, kv)
    g.in_transaction = lambda: g.link("permission", "users", "hk", "teams", "alone", role="WRITER", updatedAtTimestamp=7)
    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.edge("permission", "users", "hk", "teams", "alone") == {"role": "WRITER", "updatedAtTimestamp": 7}


async def test_a_record_naming_another_orgs_team_changes_nothing_there() -> None:
    g, kv = _with_teams(), FakeKv({})
    g.link("permission", "users", "hk", "teams", "elsewhere", role="OWNER", updatedAtTimestamp=3)
    await record_handover(
        g, kv, ORG, "u1", heir_user_id="admin1", heir_key="hk", items=[{"c": "teams", "id": "elsewhere", "at": 3, "set": {"role": None}}],
    )
    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 0
    assert g.edge("permission", "users", "hk", "teams", "elsewhere")["role"] == "OWNER"
    assert "updatedAtTimestamp" not in g.docs["teams"]["elsewhere"]
