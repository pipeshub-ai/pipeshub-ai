"""A restore inside the grace window gives back what the delete passed to the heir, unless the heir changed it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.agent_loop.skills.graph_store import transfer_skill_author
from app.services.messaging.kafka.handlers import entity
from app.services.principal_lifecycle import user_handover
from app.services.principal_lifecycle.user_handover import (
    follow_projects,
    give_back_handover,
    handover_key,
    record_handover,
)
from app.services.principal_lifecycle.user_purge import PurgeDeps, purge_user
from app.services.principal_lifecycle.user_transfer import (
    HeirNotFoundError,
    transfer_user_ownership,
)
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
    assert kv.keys[KEY] == {}


async def test_an_item_the_heir_changed_or_gave_away_stays() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.docs["apps"]["kb-1"]["name"] = "Mine now"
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
    # Sharing never makes a membership, so one the heir already had was left over too; the role opens the collection.
    assert (_role(g, "hk", "kb-1"), _role(g, "hk", "ag-1", "agentInstances"), _member(g, "hk")) == (role, role, False)
    assert (_role(g, "uk", "kb-1"), _role(g, "uk", "ag-1", "agentInstances")) == ("OWNER", "OWNER")


async def test_a_role_the_heir_was_given_in_between_stays_without_the_membership() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.link("permission", "users", "hk", "apps", "kb-1", role="WRITER")
    await _back(g, kv)
    assert _role(g, "hk", "kb-1") == "WRITER" and not _member(g, "hk")


@pytest.mark.parametrize("stop_after", range(1, 11))
async def test_a_hand_over_that_stopped_half_way_still_remembers_what_the_heir_had(stop_after: int) -> None:
    """kb-1: the heir was a reader. kb-private: nothing. Whichever write the first delivery stopped at."""
    g, kv = _world(), FakeKv({})
    g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    for kb in ("kb-1", "kb-private"):
        g.link("userAppRelation", "users", "uk", "apps", kb)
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
    assert kv.keys[KEY] and {"kb-1", "kb-private", "admin1"} <= set(cleared)  # cleared though it failed
    g.update_node_fields_if_match = whole  # type: ignore[method-assign]
    await _back(g, kv)
    assert not _member(g, "hk") and not _member(g, "hk", "kb-private") and kv.keys[KEY] == {}
    assert await _back(g, kv) == 0  # delivered once more


def _changing(g: FakeGraph, key: str, times: int, change: Callable[[dict], object]) -> None:
    """``key`` is changed just before the write that gives it back, the first ``times`` times."""
    whole, left = g.update_node_fields_if_match, times

    async def changed_first(written: str, collection: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        nonlocal left
        if written == key and left:
            left -= 1
            change(g.docs[collection][key])
        return await whole(written, collection, *args, **kwargs)

    g.update_node_fields_if_match = changed_first  # type: ignore[method-assign]


def _saved(doc: dict) -> None:
    doc["updatedAtTimestamp"] += 1


async def test_a_collection_saved_while_it_is_given_back_comes_back_in_the_same_delivery() -> None:
    """Through the real functions, from the hand-over to the last write: nothing of them is replaced."""
    g, kv = _with_skill(_world()), FakeKv({})
    await _delete(g, kv)
    _changing(g, "kb-1", 2, _saved)
    assert await _back(g, kv) == 7
    assert (_role(g, "uk", "kb-1"), _member(g, "uk"), _role(g, "hk", "kb-1"), _member(g, "hk")) == ("OWNER", True, None, False)
    assert kv.keys[KEY] == {}


async def test_an_agent_the_heir_edits_while_it_is_given_back_stays_theirs() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    _changing(g, "ag-1", 1, _saved)
    assert await _back(g, kv) == 5
    assert g.docs["agentInstances"]["ag-1"]["createdBy"] == "hk" and kv.keys[KEY] == {}


async def test_an_item_that_keeps_changing_holds_up_no_other_and_is_reported_once_by_id(caplog: pytest.LogCaptureFixture) -> None:
    g, kv = _with_skill(_world()), FakeKv({})
    g.docs["apps"]["kb-1"]["name"] = "Secret name"
    await _delete(g, kv)
    _changing(g, "kb-1", 3, _saved)
    with pytest.raises(user_handover.ItemChanged):
        await _back(g, kv)
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1" and kv.keys[KEY]
    assert g.docs["apps"]["kb-private"]["createdBy"] == "u1" and g.docs["agentSkills"]["org-1_mine"]["createdBy"] == "uk"
    # The store reports each rolled back try too, without naming anything.
    errors = [r for r in caplog.records if r.levelname == "ERROR" and hasattr(r, "target_user_id")]
    assert [(r.target_user_id, r.items) for r in errors] == [("u1", ["apps/kb-1"])]  # type: ignore[attr-defined]
    assert "Secret name" not in caplog.text

    assert await _back(g, kv) == 1  # the next delivery
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1" and not _member(g, "hk") and kv.keys[KEY] == {}


async def test_a_project_collection_that_keeps_changing_holds_up_no_other() -> None:
    g, kv = _with_project(_world(), "admin1"), FakeKv({})
    g.put("apps", "kb-q", **{k: v for k, v in g.docs["apps"]["kb-p"].items() if k != "_key"})
    g.link("permission", "users", "hk", "apps", "kb-q", role="OWNER")
    g.link("userAppRelation", "users", "hk", "apps", "kb-q")
    _changing(g, "kb-p", 3, _saved)
    returned = {"kb-p": None, "kb-q": None}
    with pytest.raises(user_handover.ItemChanged):
        await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned=returned)
    assert _role(g, "hk", "kb-q") is None and _role(g, "uk", "kb-q") == "OWNER"
    assert await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned=returned) == 1
    assert _role(g, "hk", "kb-p") is None and not _member(g, "hk", "kb-p")


@pytest.mark.parametrize("returned", [{}, {"kb-private": None}])
async def test_a_collection_created_for_someone_elses_project_does_not_come_back(returned: dict[str, str | None]) -> None:
    """Removed and invited again before the removal's event is handled: the person's own access is taken at both, then
    the hand-over records the collection by its creator, then the restore's event comes."""
    g, kv = _world(), FakeKv({})
    for kb in ("kb-1", "kb-private"):
        g.docs["apps"][kb].update(isHidden=True, hideConnector=False, name=f"project:{kb}")
        g.edges.pop(("permission", "users", "uk", "apps", kb), None)
        g.edges.pop(("userAppRelation", "users", "uk", "apps", kb), None)
    await _delete(g, kv)
    assert "kb-1" in {i["id"] for i in kv.keys[KEY]["items"]}  # type: ignore[index]

    await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1" if returned else None, returned=returned)

    assert _role(g, "uk", "kb-1") is None and not _member(g, "uk", "kb-1")
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1" and _role(g, "hk", "kb-1") == "OWNER"  # never without an owner
    assert _role(g, "uk", "kb-private") == ("OWNER" if returned else None)
    assert kv.keys[KEY] == {}


async def test_a_record_that_is_gone_meanwhile_is_not_written_again() -> None:
    g = _world()
    g.docs["apps"]["kb-1"].update(isHidden=True, name="project:p")

    class Vanishing(FakeKv):
        async def get_config(self, key: str, **_: object) -> object:
            value = self.keys.get(key)
            if self.vanishes:
                self.keys.pop(key, None)
            return value

    kv = Vanishing({})
    kv.vanishes = False
    await _delete(g, kv)
    kv.vanishes = True
    await give_back_handover(g, kv, ORG, "u1", "uk", projects_to_follow=True)
    assert KEY not in kv.keys


async def test_what_another_removal_records_meanwhile_stays_while_projects_are_to_follow() -> None:
    g, kv = _world(), FakeKv({})
    g.docs["apps"]["kb-1"].update(isHidden=True, name="project:p")
    await _delete(g, kv)
    update_node_fields_if_match = g.update_node_fields_if_match

    async def removed_meanwhile(*a: object, **k: object) -> object:
        g.update_node_fields_if_match = update_node_fields_if_match
        kv.keys[KEY] = {**kv.keys[KEY], "items": [*kv.keys[KEY]["items"], {"c": "apps", "id": "later", "at": 9}]}  # type: ignore[index]
        return await update_node_fields_if_match(*a, **k)

    g.update_node_fields_if_match = removed_meanwhile
    await give_back_handover(g, kv, ORG, "u1", "uk", projects_to_follow=True)
    assert [i["id"] for i in kv.keys[KEY]["items"]] == ["kb-1", "later"]  # type: ignore[index]


@pytest.mark.parametrize("before", [None, "READER"])
async def test_a_project_that_follows_later_ends_as_one_that_came_at_once(before: str | None) -> None:
    ends = []
    for late in (True, False):
        g, kv = _world(), FakeKv({})
        g.docs["apps"]["kb-1"].update(isHidden=True, name="project:p")
        if before:
            g.link("permission", "users", "hk", "apps", "kb-1", role=before)
        await _delete(g, kv)
        if late:
            assert await give_back_handover(g, kv, ORG, "u1", "uk", projects_to_follow=True) == 5
            assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1" and g.docs["apps"]["kb-private"]["createdBy"] == "u1"
            assert [i["id"] for i in kv.keys[KEY]["items"]] == ["kb-1"]  # type: ignore[index]
        await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-1": "WRITER"})
        assert kv.keys[KEY] == {}
        kb = g.docs["apps"]["kb-1"]
        ends.append((kb["createdBy"], kb["name"], _role(g, "uk", "kb-1"), _role(g, "hk", "kb-1"), _member(g, "hk")))
    assert ends[0] == ends[1] == ("u1", "project:p", "OWNER", before or "WRITER", False)


@pytest.mark.parametrize("beside", [None, "own", "team", "org"])
async def test_a_record_that_does_not_say_what_the_heir_had_takes_the_membership_and_no_permission(beside: str | None) -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    for item in kv.keys[KEY]["items"]:  # type: ignore[index]
        item.pop("heirRole")
        item.pop("name", None)
        item["heirMember"] = True  # what an earlier version wrote
    g.edges.pop(("permission", "users", "hk", "apps", "kb-1"))
    if beside == "own":
        g.link("permission", "users", "hk", "apps", "kb-1", role="WRITER")
    elif beside == "team":
        g.link("permission", "teams", "t", "apps", "kb-1", role="READER")
        g.link("permission", "users", "hk", "teams", "t", role="READER")
    elif beside == "org":
        g.link("permission", "organizations", ORG, "apps", "kb-1")
    others = {k: v for k, v in g.edges.items() if k[0] == "permission" and k[3:] == ("apps", "kb-1")}
    await _back(g, kv)
    assert not _member(g, "hk")
    after = {k: v for k, v in g.edges.items() if k[0] == "permission" and k[3:] == ("apps", "kb-1") and k[2] != "uk"}
    assert after == {k: v for k, v in others.items() if k[2] != "uk"}


@pytest.mark.parametrize("elsewhere", [{"isExternalUser": True}, {"sourceUserId": "s1"}])
async def test_a_membership_from_elsewhere_stays_with_the_heir_and_with_the_removed_person(elsewhere: dict) -> None:
    g, kv = _world(), FakeKv({})
    for user in ("hk", "uk"):
        g.link("userAppRelation", "users", user, "apps", "kb-1", **elsewhere)
    await _delete(g, kv)
    assert _member(g, "uk")
    await _back(g, kv)
    assert _member(g, "hk")


@pytest.mark.parametrize("named", [True, False])
async def test_a_start_or_a_sync_in_between_does_not_stop_the_give_back(named: bool) -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    if not named:  # as an earlier version recorded it
        for item in kv.keys[KEY]["items"]:  # type: ignore[index]
            item.pop("name", None)
    g.docs["apps"]["kb-private"]["updatedAtTimestamp"] += 1000
    await _back(g, kv)
    assert g.docs["apps"]["kb-private"]["createdBy"] == "u1" and g.docs["apps"]["kb-private"]["name"] == "Private"
    assert not _member(g, "hk", "kb-private") and _role(g, "hk", "kb-private") is None


@pytest.mark.parametrize("named", [True, False])
async def test_what_the_heir_keeps_is_not_open_to_the_restored_person(named: bool) -> None:
    g, kv = _world(), FakeKv({})
    g.link("userAppRelation", "users", "uk", "apps", "kb-private")
    await _delete(g, kv)
    if not named:
        for item in kv.keys[KEY]["items"]:  # type: ignore[index]
            item.pop("name", None)
    g.docs["apps"]["kb-private"]["name"] = "Mine now"
    await _back(g, kv)
    assert g.docs["apps"]["kb-private"]["createdBy"] == "admin1" and _role(g, "hk", "kb-private") == "OWNER"
    assert not _member(g, "uk", "kb-private") and _role(g, "uk", "kb-private") is None


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("kept_by", ["the heir", "a third person"])
async def test_a_membership_an_earlier_hand_over_left_the_removed_person_goes_with_what_does_not_come_back(named: bool, kept_by: str) -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    for kb in ("kb-1", "kb-private"):
        g.link("userAppRelation", "users", "uk", "apps", kb)
    if not named:
        for item in kv.keys[KEY]["items"]:  # type: ignore[index]
            item.pop("name", None)
    g.docs["apps"]["kb-private"].update({"name": "Mine now"} if kept_by == "the heir" else {"createdBy": "u2"})
    record = dict(kv.keys[KEY])  # type: ignore[call-overload]
    for _ in range(2):  # delivered again: what the first delivery gave back stays the person's
        await _back(g, kv)
        assert not _member(g, "uk", "kb-private") and _role(g, "uk", "kb-private") is None
        assert (g.docs["apps"]["kb-1"]["createdBy"], _role(g, "uk", "kb-1"), _member(g, "uk")) == ("u1", "OWNER", True)
        kv.keys[KEY] = record


async def test_a_membership_of_another_organizations_recorded_collection_is_left_alone() -> None:
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    g.put("apps", "kb-elsewhere", orgId="org-2", type="KB", createdBy="other", name="X")
    g.link("userAppRelation", "users", "uk", "apps", "kb-elsewhere")
    kv.keys[KEY]["items"].append({"c": "apps", "id": "kb-elsewhere", "at": 3, "name": "X", "set": {}})  # type: ignore[index]
    await _back(g, kv)
    assert _member(g, "uk", "kb-elsewhere")


async def test_a_second_round_trip_takes_a_membership_the_first_one_left() -> None:
    g, kv = _world(), FakeKv({})
    g.link("userAppRelation", "users", "hk", "apps", "kb-1")
    g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    for _ in range(2):
        await _delete(g, kv)
        await _back(g, kv)
        assert _role(g, "hk", "kb-1") == "READER" and not _member(g, "hk")
    del g.edges[("permission", "users", "hk", "apps", "kb-1")]  # the share ends, and nothing else is left
    assert not [k for k in g.edges if k[1:] == ("users", "hk", "apps", "kb-1")]


def _with_project(g: FakeGraph, creator: str) -> FakeGraph:
    """``kb-p``, the hidden collection of a project the heir owned while it was made or first opened."""
    g.put("users", "ek", userId="editor", orgId=ORG)
    g.put("apps", "kb-p", orgId=ORG, type="KB", isHidden=True, hideConnector=True, createdBy=creator, name="project:p", updatedAtTimestamp=3)
    g.link("permission", "users", "hk", "apps", "kb-p", role="OWNER")
    g.link("permission", "users", "ek", "apps", "kb-p", role="WRITER")
    for user in ("hk", *(["ek"] if creator == "editor" else [])):
        g.link("userAppRelation", "users", user, "apps", "kb-p")
    return g


def _with_two_heirs() -> FakeGraph:
    """The project of ``kb-p`` went to ``admin1``, an editor of it, who then was no admin any more; ``admin2`` takes the rest."""
    g = _world()
    g.put("users", "jk", userId="admin2", email="a2@test.local")
    g.put("apps", "kb-p", orgId=ORG, type="KB", isHidden=True, createdBy="u1", name="project:p")
    g.link("permission", "users", "uk", "apps", "kb-p", role="OWNER")
    g.link("permission", "users", "hk", "apps", "kb-p", role="WRITER")
    return g


OF_ADMIN1 = [{"id": "kb-p", "ownerUserId": "admin1"}]


async def _delete_with(monkeypatch: pytest.MonkeyPatch, g: FakeGraph, kv: FakeKv, **extra: object) -> entity.EntityEventService:
    svc = _handler(monkeypatch, g, kv)
    for step in ("disable_personal_connectors", "delete_user_everywhere", "org_connector_ids", "stop_user_runs"):
        monkeypatch.setattr(entity, step, AsyncMock(return_value=0))
    for step in ("_unlink_source_accounts", "_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data", "_remove_personal_oauth_apps"):
        monkeypatch.setattr(svc, step, AsyncMock())
    monkeypatch.setattr(g, "batch_upsert_nodes", AsyncMock())  # the fake replaces a whole document
    event = {"orgId": ORG, "userId": "u1", "email": "u1@test.local", "reason": "delete", "heirUserId": "admin2", **extra}
    for _ in range(2):  # delivered twice
        await svc._handle_user_deleted(event)
    return svc


@pytest.mark.parametrize("delete_data", [False, True])
async def test_the_files_of_a_project_go_to_its_owner_and_the_rest_to_the_heir(monkeypatch: pytest.MonkeyPatch, delete_data: bool) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    svc = await _delete_with(monkeypatch, g, kv, projectCollections=OF_ADMIN1, deleteData=delete_data)
    assert g.docs["apps"]["kb-p"]["createdBy"] == "admin1"
    assert (_role(g, "hk", "kb-p"), _role(g, "jk", "kb-p"), _role(g, "uk", "kb-p")) == ("OWNER", None, None)
    assert _member(g, "hk", "kb-p") and not _member(g, "jk", "kb-p")
    # What nobody else reaches is never the demoted admin's.
    assert g.docs["apps"]["kb-private"]["createdBy"] == ("u1" if delete_data else "admin2")
    assert (g.docs["apps"]["kb-1"]["createdBy"], _role(g, "hk", "kb-1")) == ("admin2", None)

    restored = {**EVENT_WITHOUT_A_LIST, "heirUserId": "admin1", "returnedCollections": [{"id": "kb-p", "heirRole": "WRITER"}]}
    for _ in range(2):
        assert await svc.process_event("userAdded", restored) is True
        assert [g.docs["apps"][k]["createdBy"] for k in ("kb-p", "kb-1", "kb-private")] == ["u1"] * 3
        assert (_role(g, "uk", "kb-p"), _role(g, "hk", "kb-p"), _role(g, "jk", "kb-p")) == ("OWNER", "WRITER", None)
    assert kv.keys[KEY] == {}


async def test_the_files_of_a_project_that_did_not_move_yet_wait_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    await _delete_with(monkeypatch, g, kv, projectCollections=[{"id": "kb-p", "ownerUserId": "u1"}])
    assert (g.docs["apps"]["kb-p"]["createdBy"], _role(g, "jk", "kb-p")) == ("u1", None)
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin2"
    await _delete_with(monkeypatch, g, kv, projectCollections=[])  # the next delete moved it to the heir
    assert g.docs["apps"]["kb-p"]["createdBy"] == "admin2"


@pytest.mark.parametrize("before", [None, "WRITER", "OWNER"])
async def test_the_files_of_a_project_that_went_on_to_the_next_heir_go_with_it(monkeypatch: pytest.MonkeyPatch, before: str | None) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    if before is None:
        del g.edges["permission", "users", "hk", "apps", "kb-p"]
    else:
        g.link("permission", "users", "hk", "apps", "kb-p", role=before)
    await _delete_with(monkeypatch, g, kv, heirUserId="admin1", projectCollections=OF_ADMIN1)
    assert (g.docs["apps"]["kb-p"]["createdBy"], _role(g, "hk", "kb-p")) == ("admin1", "OWNER")

    # admin1 is no admin any more: the next delete passed the project on to admin2.
    svc = await _delete_with(monkeypatch, g, kv, projectCollections=[{"id": "kb-p", "ownerUserId": "admin2"}])
    assert g.docs["apps"]["kb-p"]["createdBy"] == "admin2"
    # A project has one owner: an OWNER from before is one left over, and is not given again.
    before = None if before == "OWNER" else before
    assert (_role(g, "jk", "kb-p"), _role(g, "hk", "kb-p"), _role(g, "uk", "kb-p")) == ("OWNER", before, None)
    assert _member(g, "jk", "kb-p") and not _member(g, "hk", "kb-p") and not _member(g, "uk", "kb-p")
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1"  # of no project: it stays with the first heir

    restored = {**EVENT_WITHOUT_A_LIST, "heirUserId": "admin2", "returnedCollections": [{"id": "kb-p", "heirRole": None}]}
    assert await svc.process_event("userAdded", restored) is True
    assert g.docs["apps"]["kb-p"]["createdBy"] == "u1"
    assert (_role(g, "uk", "kb-p"), _role(g, "jk", "kb-p"), _role(g, "hk", "kb-p")) == ("OWNER", None, before)
    # What the first heir got and still holds comes back from them.
    for coll, key, owner in (("apps", "kb-1", "u1"), ("apps", "kb-private", "u1"), ("agentInstances", "ag-1", "uk"), ("agentTemplates", "tp-1", "uk")):
        assert g.docs[coll][key]["createdBy"] == owner
        assert g.edge("permission", "users", "hk", coll, key) is None
    assert kv.keys[KEY] == {}


async def test_a_team_given_to_two_heirs_in_turn_comes_back_from_both() -> None:
    g, kv = _with_teams(), FakeKv({})
    g.put("users", "jk", userId="admin2", email="a2@test.local", isActive=True)
    await _delete(g, kv)
    g.docs["users"]["hk"]["isActive"] = False  # removed as well: the team needs another owner

    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "u1", heir_user_id="admin2", heir_key="jk", items=items)

    for _ in range(2):  # delivered twice
        await transfer_user_ownership(g, ORG, user_key="uk", user_id="u1", heir_user_id="admin2", record=record)
    assert g.edge("permission", "users", "jk", "teams", "alone")["role"] == "OWNER"
    assert sorted(str(i.get("heirKey")) for i in kv.keys[KEY]["items"] if i["id"] == "alone") == ["None", "hk"]

    await give_back_handover(g, kv, ORG, "u1", "uk")
    assert g.edge("permission", "users", "uk", "teams", "alone")["role"] == "OWNER"
    assert [g.edge("permission", "users", who, "teams", "alone") for who in ("hk", "jk")] == [None, None]


@pytest.mark.parametrize("stop_after", range(5))
async def test_a_move_that_stopped_leaves_nothing_with_the_heir_when_the_next_delete_names_another(stop_after: int) -> None:
    g, kv = _world(), FakeKv({})
    g.rolls_back = True
    g.put("users", "jk", userId="admin2", email="a2@test.local", isActive=True)
    g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    writes, names = 0, ("update_node", "batch_create_edges", "batch_delete_edges", "ensure_app_membership")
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

    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "u1", heir_user_id="admin2", heir_key="jk", items=items)

    await transfer_user_ownership(g, ORG, user_key="uk", user_id="u1", heir_user_id="admin2", record=record)
    owners = [who for who in ("uk", "hk", "jk") if _role(g, who, "kb-1") == "OWNER"]
    creator = {"admin1": "hk", "admin2": "jk"}[g.docs["apps"]["kb-1"]["createdBy"]]
    assert owners == [creator]
    assert creator == "hk" or _role(g, "hk", "kb-1") == "READER"


async def test_only_recorded_files_of_the_organization_follow_a_project() -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    g.put("apps", "kb-elsewhere", orgId="org-2", type="KB", isHidden=True, createdBy="admin1", name="project:x")
    g.put("apps", "kb-own", orgId=ORG, type="KB", isHidden=True, createdBy="admin1", name="project:y")
    kv.keys[KEY] = {"heirUserId": "admin1", "heirKey": "hk", "items": [{"c": "apps", "id": "kb-elsewhere", "at": 1, "set": {"createdBy": "u1"}}]}
    await follow_projects(g, kv, ORG, "u1", "uk", {"kb-elsewhere": "admin2", "kb-own": "admin2"})
    assert [g.docs["apps"][k]["createdBy"] for k in ("kb-elsewhere", "kb-own")] == ["admin1"] * 2


async def test_the_files_of_a_project_stay_with_its_owner_whose_account_is_off_until_the_project_moves(monkeypatch: pytest.MonkeyPatch) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    g.docs["users"]["hk"]["isActive"] = False
    await _delete_with(monkeypatch, g, kv, projectCollections=OF_ADMIN1)
    assert (g.docs["apps"]["kb-p"]["createdBy"], _role(g, "jk", "kb-p"), _role(g, "hk", "kb-p")) == ("admin1", None, "OWNER")
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin2"

    # Their own purge passes the project on, and its files with it.
    await transfer_user_ownership(g, ORG, user_key="hk", user_id="admin1", heir_user_id="admin2", project_owners={"kb-p": "admin2"})
    assert (g.docs["apps"]["kb-p"]["createdBy"], _role(g, "jk", "kb-p"), _role(g, "hk", "kb-p")) == ("admin2", "OWNER", None)


@pytest.mark.parametrize("delete_data", [False, True])
async def test_an_owner_removed_first_passes_the_files_on_with_their_own_purge(monkeypatch: pytest.MonkeyPatch, delete_data: bool) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    # admin1, whose project it is by now, is removed first. Its files are still with u1.
    g.docs["users"]["hk"]["isActive"] = False
    await _delete_with(monkeypatch, g, kv, userId="admin1", email="a1@test.local", heirUserId="admin2", deleteData=delete_data)
    assert g.docs["apps"]["kb-p"]["createdBy"] == "u1"
    # u1's removal was announced before that, and still names admin1.
    await _delete_with(monkeypatch, g, kv, projectCollections=OF_ADMIN1, deleteData=delete_data)
    assert g.docs["apps"]["kb-p"]["createdBy"] == "admin1"

    deps = PurgeDeps(
        graph=g, config_service=kv, producer=AsyncMock(), blobs=AsyncMock(), erase_user_kv=AsyncMock(), logger=MagicMock(),
        delete_kb=AsyncMock(return_value={"success": True}),
    )  # type: ignore[arg-type]
    purged = await purge_user(
        deps, ORG, "admin1", "hk", "admin2", dry_run=False, delete_data=delete_data, project_owners={"kb-p": "admin2"},
    )
    assert (purged["state"], g.docs["apps"]["kb-p"]["createdBy"]) == ("done", "admin2")
    assert (_role(g, "jk", "kb-p"), _role(g, "hk", "kb-p"), _role(g, "uk", "kb-p")) == ("OWNER", None, None)
    assert "kb-p" not in [c.args[0] for c in deps.delete_kb.await_args_list]


async def test_an_older_sender_names_no_project_owner_and_all_goes_to_the_heir(monkeypatch: pytest.MonkeyPatch) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    await _delete_with(monkeypatch, g, kv)
    assert [g.docs["apps"][k]["createdBy"] for k in ("kb-p", "kb-1", "kb-private")] == ["admin2"] * 3
    assert not any("heirUserId" in i for i in kv.keys[KEY]["items"])


@pytest.mark.parametrize("before", [None, "READER"])
async def test_a_holder_who_is_not_the_projects_heir_keeps_only_what_they_had_before(monkeypatch: pytest.MonkeyPatch, before: str | None) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    if before:
        g.link("permission", "users", "jk", "apps", "kb-p", role=before)
    svc = await _delete_with(monkeypatch, g, kv)  # one heir for everything, as an older sender says it
    restored = {**EVENT_WITHOUT_A_LIST, "heirUserId": "admin1", "returnedCollections": [{"id": "kb-p", "heirRole": "WRITER"}]}
    assert await svc.process_event("userAdded", restored) is True
    assert g.docs["apps"]["kb-p"]["createdBy"] == "u1"
    assert (_role(g, "jk", "kb-p"), _role(g, "hk", "kb-p"), _role(g, "uk", "kb-p")) == (before, "WRITER", "OWNER")


async def test_a_project_owner_the_organization_does_not_have_gets_nothing_and_holds_up_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    g, kv = _with_two_heirs(), FakeKv({})
    g.put("users", "xk", userId="elsewhere", orgId="org-2")
    with pytest.raises(HeirNotFoundError):
        await _delete_with(monkeypatch, g, kv, projectCollections=[{"id": "kb-p", "ownerUserId": "elsewhere"}, {"id": "kb-other", "ownerUserId": "admin2"}])
    assert (g.docs["apps"]["kb-p"]["createdBy"], _role(g, "xk", "kb-p"), _role(g, "jk", "kb-p")) == ("u1", None, None)
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin2"
    assert g.docs["apps"]["kb-other"]["createdBy"] == "u2"  # not the removed person's: naming it moves nothing


@pytest.mark.parametrize("role", [None, "READER", "WRITER"])
@pytest.mark.parametrize("creator", ["admin1", "editor"])
@pytest.mark.parametrize("recorded", [True, False])
async def test_a_project_collection_made_while_the_heir_owned_the_project_comes_back(creator: str, role: str | None, recorded: bool) -> None:
    g, kv = _world(), FakeKv({})
    if recorded:
        await _delete(g, kv)
    _with_project(g, creator)
    returned = {"kb-p": role}
    for came in (7 if recorded else 1, 0):  # the event is delivered twice
        assert await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned=returned) == came
        assert (_role(g, "hk", "kb-p"), _member(g, "hk", "kb-p")) == (role, False)
        assert (_role(g, "uk", "kb-p"), _member(g, "uk", "kb-p")) == ("OWNER", True)
        assert _role(g, "ek", "kb-p") == "WRITER" and _member(g, "ek", "kb-p") is (creator == "editor")
        assert g.docs["apps"]["kb-p"]["createdBy"] == ("u1" if creator == "admin1" else "editor")


def _handler(monkeypatch: pytest.MonkeyPatch, g: FakeGraph, kv: FakeKv) -> entity.EntityEventService:
    g.docs.setdefault("organizations", {})[ORG] = {"_key": ORG}
    container = MagicMock()
    container.config_service.return_value = kv
    svc = entity.EntityEventService(logger=MagicMock(), graph_provider=g, app_container=container)  # type: ignore[arg-type]
    for step in ("_allow_answers", "_relink_source_accounts", "_adopt_existing_person", "_get_or_create_knowledge_base", "_get_or_create_all_team_and_add_user"):
        monkeypatch.setattr(svc, step, AsyncMock())
    monkeypatch.setattr(svc, "_schedule_connector_link", MagicMock())
    return svc


# A restore as the API service of the version before this list announces it, key for key.
EVENT_WITHOUT_A_LIST = {"orgId": ORG, "userId": "u1", "email": "u1@test.local", "syncAction": "immediate", "restored": True}


@pytest.mark.parametrize(("event", "came"), [
    ({}, ["kb-1", "kb-private"]),
    ({"returnedCollections": []}, []),
    ({"heirUserId": "admin1", "returnedCollections": [{"id": "kb-private", "heirRole": None}]}, ["kb-private"]),
    ({"projectsToFollow": True}, []),
], ids=["no list", "empty list", "one named", "to follow"])
async def test_the_list_of_the_event_decides_which_project_collections_come_back(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, Any], came: list[str],
) -> None:
    """An event without the list says nothing about the projects: what is recorded comes back."""
    g, kv = _world(), FakeKv({})
    for kb in ("kb-1", "kb-private"):
        g.docs["apps"][kb].update(isHidden=True, name=f"project:{kb}")
    await _delete(g, kv)
    svc = _handler(monkeypatch, g, kv)
    for _ in range(2):  # delivered twice
        assert await svc.process_event("userAdded", {**EVENT_WITHOUT_A_LIST, **event}) is True
        assert [kb for kb in ("kb-1", "kb-private") if g.docs["apps"][kb]["createdBy"] == "u1"] == came
        for kb in ("kb-1", "kb-private"):
            back = kb in came
            assert (_role(g, "uk", kb), _role(g, "hk", kb)) == (("OWNER", None) if back else (_role(g, "uk", kb), "OWNER"))
            assert _member(g, "uk", kb) is back
            assert not (back and _member(g, "hk", kb))
    assert g.docs["agentInstances"]["ag-1"]["createdBy"] == "uk"  # everything else came back each time
    assert bool(kv.keys[KEY]) is ("projectsToFollow" in event)


async def test_a_collection_the_heir_renamed_or_passed_on_stays_without_a_list_too(monkeypatch: pytest.MonkeyPatch) -> None:
    g, kv = _world(), FakeKv({})
    for kb in ("kb-1", "kb-private"):
        g.docs["apps"][kb].update(isHidden=True, name=f"project:{kb}")
    await _delete(g, kv)
    g.docs["apps"]["kb-1"]["name"] = "Mine now"
    g.docs["apps"]["kb-private"]["createdBy"] = "u2"
    assert await _handler(monkeypatch, g, kv).process_event("userAdded", EVENT_WITHOUT_A_LIST) is True
    assert (g.docs["apps"]["kb-1"]["createdBy"], g.docs["apps"]["kb-private"]["createdBy"]) == ("admin1", "u2")


async def test_a_project_opened_first_by_the_heir_comes_back_with_the_event_of_the_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    """The person is removed while their project has no files, the heir opens them, the person is invited back. The API
    half of the same order: user-lifecycle.service.test.ts, "files of a project first opened by the heir"; on the real
    stores: fresh_org_support.py, "project, made by the heir"."""
    g, kv = _world(), FakeKv({})
    await _delete(g, kv)
    assert "kb-p" not in {i["id"] for i in kv.keys[KEY]["items"]}
    _with_project(g, "admin1")
    svc = _handler(monkeypatch, g, kv)
    event = {**EVENT_WITHOUT_A_LIST, "heirUserId": "admin1", "returnedCollections": [{"id": "kb-p", "heirRole": None}]}
    for _ in range(2):  # delivered twice
        assert await svc._handle_user_added(event) is True
        assert (g.docs["apps"]["kb-p"]["createdBy"], _role(g, "uk", "kb-p"), _member(g, "uk", "kb-p")) == ("u1", "OWNER", True)
        assert (_role(g, "hk", "kb-p"), _member(g, "hk", "kb-p"), kv.keys[KEY]) == (None, False, {})


@pytest.mark.parametrize("event", ["names the wrong heir", "is old: a third person holds it", "is repeated"])
async def test_an_event_gives_no_collection_the_heir_does_not_hold(event: str) -> None:
    g, kv = _with_project(_world(), "admin1"), FakeKv({})
    heir = "admin1"
    if event == "names the wrong heir":
        heir = "u2"
    elif event == "is old: a third person holds it":
        g.docs["apps"]["kb-p"]["createdBy"] = "u2"
        del g.edges[("permission", "users", "hk", "apps", "kb-p")]
        g.link("permission", "users", "u2k", "apps", "kb-p", role="OWNER")
        g.link("userAppRelation", "users", "uk", "apps", "kb-p")  # left by an earlier version
    else:
        await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id=heir, returned={"kb-p": None})
    kb, before = dict(g.docs["apps"]["kb-p"]), dict(g.edges)
    if event.startswith("is old"):
        del before[("userAppRelation", "users", "uk", "apps", "kb-p")]
    assert await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id=heir, returned={"kb-p": "WRITER"}) == 0
    assert g.edges == before and g.docs["apps"]["kb-p"] == kb


async def test_an_heir_without_a_permission_gets_none_with_the_give_back() -> None:
    """It may have been taken away after the event named their role in the project."""
    g, kv = _with_project(_world(), "admin1"), FakeKv({})
    del g.edges[("permission", "users", "hk", "apps", "kb-p")]
    await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-p": "READER"})
    assert _role(g, "hk", "kb-p") is None and not _member(g, "hk", "kb-p") and _role(g, "uk", "kb-p") == "OWNER"


async def test_the_recorded_collection_of_a_returned_project_comes_back_whatever_it_is_called_now() -> None:
    g, kv = _world(), FakeKv({})
    g.docs["apps"]["kb-private"]["isHidden"] = True
    await _delete(g, kv)
    g.docs["apps"]["kb-private"].update(name="Renamed", updatedAtTimestamp=1)
    await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-private": None})
    kb = g.docs["apps"]["kb-private"]
    assert (kb["createdBy"], kb["name"], kb["hideConnector"]) == ("u1", "Private", True)
    assert not _member(g, "hk", "kb-private") and _role(g, "hk", "kb-private") is None


@pytest.mark.parametrize(("before", "after"), [("OWNER", "READER"), ("WRITER", "WRITER"), (None, "READER")])
async def test_an_ownership_left_over_on_a_recorded_project_collection_becomes_the_projects_role(before: str | None, after: str | None) -> None:
    g, kv = _world(), FakeKv({})
    g.docs["apps"]["kb-1"]["isHidden"] = True
    if before:
        g.link("permission", "users", "hk", "apps", "kb-1", role=before)
    await _delete(g, kv)
    await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-1": "READER"})
    assert _role(g, "hk", "kb-1") == after and not _member(g, "hk")


@pytest.mark.parametrize("before", ["READER", "WRITER", "OWNER"])
async def test_an_heir_who_is_no_member_of_the_project_any_more_keeps_nothing_on_its_files(before: str) -> None:
    """The project's owner removed them before the restore was finished."""
    g, kv = _world(), FakeKv({})
    g.docs["apps"]["kb-1"]["isHidden"] = True
    g.link("permission", "users", "hk", "apps", "kb-1", role=before)
    await _delete(g, kv)
    await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-1": None})
    assert _role(g, "hk", "kb-1") is None and not _member(g, "hk") and _role(g, "uk", "kb-1") == "OWNER"


@pytest.mark.parametrize("change", [{"orgId": "org-2"}, {"isHidden": False}, {"type": "DRIVE"}, {"isDeleted": True}])
async def test_a_returned_collection_must_be_a_hidden_one_of_the_organization(change: dict) -> None:
    g, kv = _with_project(_world(), "admin1"), FakeKv({})
    g.docs["apps"]["kb-p"].update(change)
    before = dict(g.edges)
    assert await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-p": None}) == 0
    assert g.edges == before and g.docs["apps"]["kb-p"]["createdBy"] == "admin1"


async def test_an_heir_of_another_organization_changes_nothing() -> None:
    g, kv = _with_project(_world(), "admin1"), FakeKv({})
    g.docs["users"]["hk"]["orgId"] = "org-2"
    before = dict(g.edges)
    assert await give_back_handover(g, kv, ORG, "u1", "uk", heir_user_id="admin1", returned={"kb-p": None}) == 0
    assert g.edges == before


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


@pytest.mark.parametrize("before", [None, "READER", "WRITER"])
async def test_a_record_written_by_the_version_before_is_given_back_the_same(before: str | None) -> None:
    """That version recorded the heir's role with every item, None for none, and the name with a collection only."""
    items = {"apps": "kb-1", "agentInstances": "ag-1", "agentTemplates": "tp-1", "agentSkills": "org-1_mine"}
    g, kv = _with_skill(_world()), FakeKv({})
    for coll, key in items.items():
        if before:
            g.link("permission", "users", "hk", coll, key, role=before)
    await _delete(g, kv)
    moved = {(i["c"], i["id"]): i for i in kv.keys[KEY]["items"]}
    kv.keys[KEY] = {"heirUserId": "admin1", "heirKey": "hk", "items": [
        {
            "c": coll, "id": key, "at": moved[coll, key]["at"], "heirRole": before, "set": moved[coll, key]["set"],
            **({"name": g.docs[coll][key]["name"]} if coll == "apps" else {}),
        } for coll, key in items.items()
    ]}

    assert await give_back_handover(g, kv, ORG, "u1", "uk") == 4

    for coll, key in items.items():
        assert g.docs[coll][key]["createdBy"] == ("u1" if coll == "apps" else "uk")
        assert (g.edge("permission", "users", "uk", coll, key) or {}).get("role") == "OWNER"
        assert (g.edge("permission", "users", "hk", coll, key) or {}).get("role") == before
    assert not _member(g, "hk") and kv.keys[KEY] == {}


class _Closable(FakeGraph):
    """With the two writes a removal makes of its own: closing custom sources fails ``busy`` times first."""

    busy = 0
    closed = 0

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
        for n in nodes:
            self.docs.setdefault(collection, {}).setdefault(n["id"], {"_key": n["id"]}).update({k: v for k, v in n.items() if k != "id"})
        return True

    async def close_push_doors(self, org_id: str, user_ids: list[str]) -> int:
        assert (org_id, user_ids) == (ORG, ["u1"])
        if self.busy:
            self.busy -= 1
            raise TimeoutError("busy")
        self.closed += 1
        return 1


async def _removed(busy: int, monkeypatch: pytest.MonkeyPatch) -> tuple[_Closable, FakeKv, AsyncMock]:
    """The world after the event of a removal, delivered until it is through."""
    g, kv = _Closable(), FakeKv({user_connections_path: {"token": "t"}})
    made = _with_skill(_with_teams())
    g.docs, g.edges, g.busy = made.docs, made.edges, busy
    g.put("apps", "drive", orgId=ORG, type="Google Drive", scope="personal", createdBy="u1", isActive=True)
    g.put("apps", "jira", orgId=ORG, type="Jira", scope="team", isActive=True)
    producer = MagicMock(send_message=AsyncMock(return_value=True))
    for step in ("notify_principals_changed", "stop_user_runs"):
        monkeypatch.setattr(entity, step, AsyncMock())
    svc = entity.EntityEventService(
        logger=MagicMock(), graph_provider=g, app_container=MagicMock(config_service=lambda: kv, messaging_producer=producer),
    )
    for step in ("_unlink_source_accounts", "_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data", "_remove_personal_oauth_apps"):
        setattr(svc, step, AsyncMock())
    event = {"orgId": ORG, "userId": "u1", "email": "u1@test.local", "reason": "delete", "heirUserId": "admin1"}
    for _ in range(busy):
        with pytest.raises(TimeoutError, match="busy"):
            await svc._handle_user_deleted(event)
    assert await svc._handle_user_deleted(event) is True
    return g, kv, producer.send_message


user_connections_path = "/services/connectors/jira/users/u1"


def _without_times(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, dict):
        return {k: _without_times(v) for k, v in value.items() if "imestamp" not in str(k) and k != "at"}
    return [_without_times(v) for v in value] if isinstance(value, list) else value


async def test_a_removal_repeated_because_closing_was_busy_ends_as_one_that_was_not(monkeypatch: pytest.MonkeyPatch) -> None:
    once, kv_once, told_once = await _removed(0, monkeypatch)
    often, kv_often, told_often = await _removed(2, monkeypatch)
    assert (once.closed, often.closed) == (1, 1)
    assert _without_times(often.docs) == _without_times(once.docs)
    assert _without_times(often.edges) == _without_times(once.edges)
    assert once.docs["apps"]["kb-1"]["createdBy"] == "admin1", "nothing was handed over: the comparison says nothing"
    assert user_connections_path not in kv_often.keys

    def record(kv: FakeKv) -> Any:  # noqa: ANN401
        found = _without_times(kv.keys[KEY])
        return {**found, "items": sorted(found["items"], key=lambda i: (i["c"], i["id"]))}

    assert record(kv_often) == record(kv_once)
    # The connector is only asked to stop, by an event that finds it stopped the second time.
    assert [c.kwargs["key"] for c in told_once.await_args_list] == ["drive"]
    assert {c.kwargs["key"] for c in told_often.await_args_list} == {"drive"}
    assert {c.kwargs["message"]["eventType"] for c in told_often.await_args_list} == {"appDisabled"}

    # And a restore gives the same back.
    for g, kv in ((once, kv_once), (often, kv_often)):
        await give_back_handover(g, kv, ORG, "u1", "uk")
    assert _without_times(often.docs) == _without_times(once.docs)
    assert _without_times(often.edges) == _without_times(once.edges)
    assert often.docs["apps"]["kb-1"]["createdBy"] == "u1"
