"""A restore inside the grace window gives back what the delete passed to the heir, unless the heir changed it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.skills.graph_store import transfer_skill_author
from app.services.principal_lifecycle import user_handover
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

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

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
    await _delete(g, kv)
    assert {i["id"] for i in kv.keys[KEY]["items"]} == {"kb-1", "kb-private", "ag-1", "ag-svc", "ag-bound", "tp-1", "org-1_mine"}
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


async def test_an_item_the_heir_changed_or_gave_away_stays() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.docs["apps"]["kb-1"]["updatedAtTimestamp"] += 1  # the heir renamed it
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


def _role(g: FakeGraph, user: str, key: str, coll: str = "apps") -> str | None:
    return (g.edge("permission", "users", user, coll, key) or {}).get("role")


def _member(g: FakeGraph, user: str, kb: str = "kb-1") -> bool:
    return g.edge("userAppRelation", "users", user, "apps", kb) is not None


async def _back(g: FakeGraph, kv: FakeKv) -> int:
    return await give_back_handover(g, kv, ORG, "u1", "uk")


async def test_an_heir_with_nothing_before_holds_nothing_after_the_give_back() -> None:
    g, kv = _with_skill(_world()), FakeKv({})
    before = {k for k in g.edges if k[2] == "hk"}
    await _delete(g, kv)
    assert _member(g, "hk") and _member(g, "hk", "kb-private")
    assert await _back(g, kv) == 7
    assert {k for k in g.edges if k[2] == "hk"} == before  # every kind: collections, agents, templates, skills
    assert _member(g, "uk") and _role(g, "uk", "kb-1") == "OWNER"


@pytest.mark.parametrize("role", ["READER", "WRITER", "OWNER"])
@pytest.mark.parametrize("member", [False, True])
async def test_an_heir_with_a_role_before_has_it_again(role: str, member: bool) -> None:
    g, kv = _world(), FakeKv({})
    g.link("permission", "users", "hk", "apps", "kb-1", role=role)
    g.link("permission", "users", "hk", "agentInstances", "ag-1", role=role)
    if member:
        g.link("userAppRelation", "users", "hk", "apps", "kb-1")
    await _delete(g, kv)
    assert _role(g, "hk", "kb-1") == "OWNER"
    await _delete(g, kv)
    await _back(g, kv)
    assert (_role(g, "hk", "kb-1"), _role(g, "hk", "ag-1", "agentInstances"), _member(g, "hk")) == (role, role, member)
    assert (_role(g, "uk", "kb-1"), _role(g, "uk", "ag-1", "agentInstances")) == ("OWNER", "OWNER")


async def test_a_role_the_heir_was_given_in_between_stays_without_the_membership() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.link("permission", "users", "hk", "apps", "kb-1", role="WRITER")
    await _back(g, kv)
    assert _role(g, "hk", "kb-1") == "WRITER" and not _member(g, "hk")


@pytest.mark.parametrize("stop_after", range(1, 9))
async def test_a_hand_over_that_stopped_half_way_still_remembers_what_the_heir_had(stop_after: int) -> None:
    """kb-1: the heir was a reader. kb-private: nothing. Whichever write the first delivery stopped at."""
    g, kv = _world(), FakeKv({})
    g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    writes = 0
    names = ("batch_create_edges", "batch_delete_edges", "ensure_app_membership", "update_node")
    real = {n: getattr(g, n) for n in names}

    def stopping(name: str) -> Callable[..., Awaitable[Any]]:
        async def run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            nonlocal writes
            writes += 1
            if writes > stop_after:
                raise ConnectionError("stopped")
            return await real[name](*args, **kwargs)
        return run

    for n in names:
        setattr(g, n, stopping(n))
    with pytest.raises(ConnectionError):
        await _delete(g, kv)
    for n in names:
        setattr(g, n, real[n])
    await _delete(g, kv)
    assert g.docs["apps"]["kb-1"]["createdBy"] == g.docs["apps"]["kb-private"]["createdBy"] == "admin1"

    await _back(g, kv)

    assert _role(g, "hk", "kb-1") == "READER" and _role(g, "hk", "kb-private") is None
    assert not _member(g, "hk") and not _member(g, "hk", "kb-private")


async def test_a_give_back_that_failed_is_finished_by_the_next_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    cleared: list[str] = []

    async def kb_changed(kb_id: str, org_id: str) -> None:
        assert org_id == ORG
        cleared.append(kb_id)

    async def people_changed(org_id: str, *, user_ids: list[str]) -> None:
        assert org_id == ORG
        cleared.extend(user_ids)

    monkeypatch.setattr(user_handover, "notify_kb_records_changed", kb_changed)
    monkeypatch.setattr(user_handover, "notify_principals_changed", people_changed)
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    # The fake writes at once, so the failure is put before the transaction of the second collection changes anything.
    whole, calls = g.update_node_fields_if_match, 0

    async def second_fails(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ConnectionError("stopped")
        return await whole(*args, **kwargs)

    g.update_node_fields_if_match = second_fails  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await _back(g, kv)
    assert KEY in kv.keys and {"kb-1", "kb-private", "admin1"} <= set(cleared)  # cleared though it failed
    g.update_node_fields_if_match = whole  # type: ignore[method-assign]
    await _back(g, kv)
    assert not _member(g, "hk") and not _member(g, "hk", "kb-private") and KEY not in kv.keys
    assert await _back(g, kv) == 0  # delivered once more


@pytest.mark.parametrize(("beside", "stays"), [
    (None, False), ("own", True), ("team", True), ("org", True), ("team membership", True), ("another person's", False),
    ("a team they are not in", False),
])
async def test_a_record_that_does_not_say_what_the_heir_had_goes_by_their_other_permissions(beside: str | None, stays: bool) -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    for item in kv.keys[KEY]["items"]:  # type: ignore[index]
        item.pop("heirRole")
        item.pop("heirMember", None)
    if beside == "own":
        g.link("permission", "users", "hk", "apps", "kb-1", role="WRITER")
    elif beside in ("team", "team membership", "a team they are not in"):
        g.link("userAppRelation" if beside == "team membership" else "permission", "teams", "t", "apps", "kb-1")
        if beside != "a team they are not in":
            g.link("permission", "users", "hk", "teams", "t", role="READER")
    elif beside == "org":
        g.link("permission", "organizations", ORG, "apps", "kb-1")
    elif beside:
        g.link("permission", "users", "someone", "apps", "kb-1", role="READER")
    await _back(g, kv)
    assert _member(g, "hk") is stays
    assert _role(g, "hk", "kb-1") == ("WRITER" if beside == "own" else None)


async def test_nobody_else_and_no_other_organizations_collection_changes() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.link("userAppRelation", "users", "someone", "apps", "kb-1")
    g.link("permission", "users", "someone", "apps", "kb-1", role="WRITER")
    # A record that names a collection of another organization the heir's id also created.
    g.put("apps", "kb-elsewhere", orgId="org-2", type="KB", createdBy="admin1", updatedAtTimestamp=3)
    g.link("permission", "users", "hk", "apps", "kb-elsewhere", role="OWNER")
    g.link("userAppRelation", "users", "hk", "apps", "kb-elsewhere")
    kv.keys[KEY]["items"].append({"c": "apps", "id": "kb-elsewhere", "at": 3, "set": {"createdBy": "u1"}})  # type: ignore[index]
    await _back(g, kv)
    assert _member(g, "someone") and _role(g, "someone", "kb-1") == "WRITER"
    assert g.docs["apps"]["kb-elsewhere"]["createdBy"] == "admin1"
    assert _member(g, "hk", "kb-elsewhere") and _role(g, "hk", "kb-elsewhere") == "OWNER"


@pytest.mark.parametrize("first", ["the first person", "the heir"])
async def test_a_collection_passed_on_twice_leaves_no_access_with_the_last_heir(first: str) -> None:
    g, kv = _world(), FakeKv({})
    g.put("users", "jk", userId="admin2", email="a2@test.local")
    await _delete(g, kv)

    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "admin1", heir_user_id="admin2", heir_key="jk", items=items)

    await transfer_user_ownership(g, ORG, user_key="hk", user_id="admin1", heir_user_id="admin2", record=record)
    assert _member(g, "jk") and g.docs["apps"]["kb-1"]["createdBy"] == "admin2"

    restores = [("u1", "uk"), ("admin1", "hk")]
    for user_id, user_key in restores if first == "the first person" else restores[::-1]:
        await give_back_handover(g, kv, ORG, user_id, user_key)

    assert not _member(g, "jk") and _role(g, "jk", "kb-1") is None
    owner = g.docs["apps"]["kb-1"]["createdBy"]
    assert _role(g, {"u1": "uk", "admin1": "hk"}[owner], "kb-1") == "OWNER"
