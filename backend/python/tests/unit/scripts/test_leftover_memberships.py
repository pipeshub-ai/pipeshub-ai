"""The operator command that removes collection memberships that are not the holder's own: no normal access is lost, it changes nothing without ``--apply``, stays inside its organization and limit, and nothing starts it by itself."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.containers import indexing
from app.scripts import leftover_memberships
from app.scripts.leftover_memberships import (
    ProjectsFileError,
    build_parser,
    finish_give_backs,
    read_projects,
    remove_leftover_memberships,
)
from app.services.principal_lifecycle.user_handover import (
    ItemChanged,
    handover_key,
    record_handover,
)
from app.services.principal_lifecycle.user_transfer import transfer_user_ownership
from tests.unit.services.principal_lifecycle.support import FakeGraph, FakeKv

if TYPE_CHECKING:
    from collections.abc import Callable

ORG = "org-1"
APP = Path(leftover_memberships.__file__).parents[1]


def _world() -> FakeGraph:
    """``hk`` is a member of ``kb-1``, which ``uk`` created, and holds nothing else there."""
    g = FakeGraph()
    for key, user_id in (("uk", "u1"), ("hk", "admin1")):
        g.put("users", key, userId=user_id, orgId=ORG)
    g.put("apps", "kb-1", orgId=ORG, type="KB", createdBy="u1")
    for key in ("uk", "hk"):
        g.link("userAppRelation", "users", key, "apps", "kb-1", isExternalUser=False)
    g.link("permission", "users", "uk", "apps", "kb-1", role="OWNER")
    return g


def _is_member(g: FakeGraph, user: str = "hk", kb: str = "kb-1") -> bool:
    return g.edge("userAppRelation", "users", user, "apps", kb) is not None


def _in_group(g: FakeGraph, coll: str, target: tuple[str, str]) -> None:
    g.link("permission", "users", "hk", coll, "holder", type="USER", role="READER")
    g.link("permission", coll, "holder", *target, role="READER")


def _team_member(g: FakeGraph) -> None:
    g.link("permission", "users", "hk", "teams", "all_org-1", role="READER")
    g.link("userAppRelation", "teams", "all_org-1", "apps", "kb-1")


def _record_grant(g: FakeGraph) -> None:
    g.put("records", "r1", connectorId="kb-1")
    g.link("permission", "users", "hk", "records", "r1", type="USER", role="READER")


def _created_by(g: FakeGraph, creator: str, **fields: object) -> None:
    g.docs["apps"]["kb-1"].update(createdBy=creator, **fields)
    del g.edges[("userAppRelation", "users", "uk", "apps", "kb-1")]


def _hidden(g: FakeGraph) -> None:
    """A project's collection its creator still has a role on."""
    _created_by(g, "admin1", isHidden=True)
    g.link("permission", "users", "hk", "apps", "kb-1", role="WRITER")


STAYS: dict[str, tuple[str, Callable[[FakeGraph], object]]] = {
    "created it": ("creator", lambda g: _created_by(g, "admin1")),
    "created it, stored by graph key": ("creator", lambda g: _created_by(g, "hk")),
    "created a project's, with a role": ("creator", _hidden),
    "outside collaborator": ("from_elsewhere", lambda g: g.link("userAppRelation", "users", "hk", "apps", "kb-1", isExternalUser=True)),
    "source system": ("from_elsewhere", lambda g: g.link("userAppRelation", "users", "hk", "apps", "kb-1", sourceUserId="s1")),
}
UNCLEAR: dict[str, tuple[str, Callable[[FakeGraph], object]]] = {
    "group": ("something_else_lets_in", lambda g: _in_group(g, "groups", ("apps", "kb-1"))),
    "role": ("something_else_lets_in", lambda g: _in_group(g, "roles", ("apps", "kb-1"))),
    "organization": ("something_else_lets_in", lambda g: g.link("permission", "organizations", ORG, "apps", "kb-1", role="READER")),
    "team with a membership": ("something_else_lets_in", _team_member),
    "grant on a file": ("something_else_lets_in", _record_grant),
    "no creator": ("no_creator", lambda g: g.docs["apps"]["kb-1"].pop("createdBy")),
    # An old collection whose owner has a new account id, and no OWNER permission: the membership is all they have.
    "creator not found": ("creator_not_found", lambda g: (
        g.docs["apps"]["kb-1"].update(createdBy="gone"), g.edges.pop(("permission", "users", "uk", "apps", "kb-1")),
    )),
    "creator of another organization": ("creator_not_found", lambda g: g.docs["users"]["uk"].update(orgId="org-2")),
    "user of another organization": ("holder_not_found", lambda g: g.docs["users"]["hk"].update(orgId="org-2")),
    "unknown user": ("holder_not_found", lambda g: g.docs["users"].pop("hk")),
}


@pytest.mark.parametrize("kind", [*STAYS, *UNCLEAR])
async def test_a_membership_that_is_the_holders_own_or_unclear_is_never_removed(kind: str) -> None:
    g = _world()
    reason, give = {**STAYS, **UNCLEAR}[kind]
    give(g)
    before = dict(g.edges)
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert (result["found"], result["removed"]) == ([], 0)
    assert result["kept"][reason] >= 1
    assert ({"collection": "kb-1", "user": "hk", "why": reason} in result["unclear"]) is (kind in UNCLEAR)
    assert g.edges == before


@pytest.mark.parametrize("beside", ["OWNER", "WRITER", "COMMENTER", "READER", "team"])
async def test_a_membership_beside_a_permission_goes_and_the_permission_stays(beside: str) -> None:
    g = _world()
    if beside == "team":
        _in_group(g, "teams", ("apps", "kb-1"))
    else:
        g.link("permission", "users", "hk", "apps", "kb-1", role=beside)
    before = set(g.edges)
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert result["removed"] == 1
    assert before - set(g.edges) == {("userAppRelation", "users", "hk", "apps", "kb-1")}


async def test_a_restored_person_is_no_member_of_what_the_heir_kept() -> None:
    """The heir had renamed the collection, so it stayed theirs when the person came back."""
    g = _world()
    g.docs["apps"]["kb-1"].update(createdBy="admin1", name="Mine now")
    del g.edges[("permission", "users", "uk", "apps", "kb-1")]
    g.link("permission", "users", "hk", "apps", "kb-1", role="OWNER")
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert result["found"] == [{"collection": "kb-1", "user": "uk"}]
    assert not _is_member(g, "uk") and _is_member(g, "hk")


async def test_the_creator_of_a_projects_collection_without_a_role_is_no_member() -> None:
    g = _world()
    g.docs["apps"]["kb-1"].update(isHidden=True, createdBy="admin1")
    # Without the projects they may be a member who only lacks the role.
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert _is_member(g) and {"collection": "kb-1", "user": "hk", "why": "project_not_checked"} in result["unclear"]
    result = await remove_leftover_memberships(g, ORG, apply=True, projects=_projects())  # type: ignore[arg-type]
    assert not _is_member(g) and result["project_collections_not_checked"] == []


@pytest.mark.parametrize("creator", ["admin1", "u1"])
@pytest.mark.parametrize("member", ["viewer", "editor"])
async def test_a_person_without_a_permission_gets_none_from_the_file_and_is_listed(creator: str, member: str) -> None:
    """They may have been removed from the project after the file was written: that does not change the collection."""
    projects = _projects({"type": "user", "id": "admin1", "role": member})
    lists = []
    for apply in (False, True):
        g = _project_world(creator)
        del g.edges[("permission", "users", "hk", "apps", "kb-1")]
        result = await remove_leftover_memberships(g, ORG, apply=apply, projects=projects)  # type: ignore[arg-type]
        lists.append((result["given_to_project_owner"], result["unclear"]))
    assert lists[0] == lists[1] == (
        [{"collection": "kb-1", "from": "hk", "to": "uk", "role": None}],
        [{"collection": "kb-1", "user": "hk", "why": "member_without_a_role"}],
    )
    assert (_role(g, "hk"), _is_member(g)) == (None, False) and _role(g, "uk") == "OWNER"


async def test_a_viewer_who_edits_through_a_team_is_only_listed() -> None:
    g = _project_world()
    g.link("permission", "users", "hk", "teams", "t")
    before = dict(g.edges)
    projects = _projects({"type": "user", "id": "admin1", "role": "viewer"}, {"type": "team", "id": "t", "role": "editor"})
    result = await remove_leftover_memberships(g, ORG, apply=True, projects=projects)  # type: ignore[arg-type]
    assert {"collection": "kb-1", "user": "hk", "why": "may_edit_through_a_team"} in result["unclear"] and g.edges == before
    assert result["project_collections_refused"] == ["kb-1"]


async def test_a_collection_that_changes_while_it_is_given_is_refused_and_the_others_go_on(monkeypatch: pytest.MonkeyPatch) -> None:
    g = _project_world()
    g.put("apps", "kb-2", orgId=ORG, type="KB", createdBy="u1")
    g.link("userAppRelation", "users", "hk", "apps", "kb-2", isExternalUser=False)
    monkeypatch.setattr(leftover_memberships, "give_back_item", AsyncMock(side_effect=ItemChanged("kb-1")))
    result = await remove_leftover_memberships(g, ORG, apply=True, projects=_projects())  # type: ignore[arg-type]
    assert (result["project_collections_refused"], result["given_to_project_owner"], result["finished"]) == (["kb-1"], [], True)
    assert {"collection": "kb-1", "user": "hk", "why": "changed_since_the_file"} in result["unclear"]
    assert result["found"] == [{"collection": "kb-2", "user": "hk"}] and g.docs["apps"]["kb-1"]["createdBy"] == "admin1"


async def test_inside_the_removal_everybody_is_read_in_its_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    g, kb = _world(), {"id": "kb-1", "createdBy": "someone"}
    reads: list[object] = []
    for name in ("get_user_by_user_id", "get_document"):
        async def read(*args: object, _of: Callable = getattr(g, name), **kwargs: object) -> dict | None:
            reads.append(kwargs.get("transaction", args[2] if len(args) > 2 else None))
            return await _of(*args, **kwargs)
        monkeypatch.setattr(g, name, read)
    assert await leftover_memberships.kept_because(g, ORG, kb, "hk", "txn") == "creator_not_found"  # type: ignore[arg-type]
    assert len(reads) == 4 and set(reads) == {"txn"}


async def test_collections_of_projects_that_were_not_looked_at_are_named() -> None:
    g = _project_world()
    g.put("apps", "kb-2", orgId=ORG, type="KB", isHidden=True, createdBy="admin1")
    g.put("apps", "kb-3", orgId=ORG, type="KB", createdBy="u1")
    for projects, left in ((None, ["kb-1", "kb-2"]), (_projects(), ["kb-2"])):
        result = await remove_leftover_memberships(g, ORG, projects=projects)  # type: ignore[arg-type]
        assert (result["collections_checked"], result["project_collections_not_checked"]) == (3, left)


def _runs_on(g: FakeGraph, monkeypatch: pytest.MonkeyPatch, kv: FakeKv | None = None) -> None:
    g.disconnect = AsyncMock()  # type: ignore[attr-defined]
    container = MagicMock()
    container.graph_provider = AsyncMock(return_value=g)
    container.config_service.return_value = kv or FakeKv({})
    monkeypatch.setattr(indexing.IndexingAppContainer, "init", MagicMock(return_value=container))


@pytest.mark.parametrize(("known", "hidden", "code", "says"), [
    (True, False, 0, ""), (False, False, 2, "the organization does not exist"), (True, True, 3, "NOT CHECKED: 1 "),
])
async def test_the_exit_code_tells_nothing_found_from_not_looked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], known: bool, hidden: bool, code: int, says: str,
) -> None:
    g = FakeGraph()
    if known:
        g.put("organizations", ORG)
    g.put("apps", "kb-1", orgId=ORG, type="KB", isHidden=hidden, createdBy="u1")
    _runs_on(g, monkeypatch)
    assert await leftover_memberships._main(["--org", ORG]) == code
    out, err = capsys.readouterr()
    assert says in err and bool(err) is bool(says) and bool(out) is known


@pytest.mark.parametrize(("limit", "code"), [("1", 3), ("2", 0)])
async def test_a_run_that_its_limit_stopped_does_not_end_as_a_finished_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str, code: int,
) -> None:
    g = _world()
    g.put("organizations", ORG)
    g.put("apps", "kb-2", orgId=ORG, type="KB", createdBy="u1")
    _runs_on(g, monkeypatch)
    assert await leftover_memberships._main(["--org", ORG, "--limit", limit]) == code
    out, err = capsys.readouterr()
    assert json.loads(out)["finished"] is (code == 0) and err.startswith("NOT FINISHED") is (code == 3)


@pytest.mark.parametrize(("at", "owner", "why"), [(10, "u1", None), (5, "u1", "changed_since_the_file"), (10, "nobody", "project_owner_not_found")])
async def test_a_listed_project_that_was_refused_does_not_end_as_a_settled_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, at: int, owner: str, why: str | None,
) -> None:
    g = _project_world()
    g.put("organizations", ORG)
    _runs_on(g, monkeypatch)
    file = tmp_path / "projects.json"
    file.write_text(json.dumps({"org": ORG, "at": at, "projects": [{"collection": "kb-1", "owner": owner, "members": []}]}))
    assert await leftover_memberships._main(["--org", ORG, "--projects", str(file)]) == (3 if why else 0)
    out, err = capsys.readouterr()
    result = json.loads(out)
    assert result["project_collections_refused"] == (["kb-1"] if why else []) and err.startswith("REFUSED: 1 ") is bool(why)
    assert [u["why"] for u in result["unclear"]] == ([why] if why else [])


async def test_the_summary_counts_the_members_without_a_role(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    file = tmp_path / "projects.json"
    file.write_text(json.dumps({"org": ORG, "at": 10, "projects": [
        {"collection": "kb-1", "owner": "u1", "members": [{"type": "user", "id": "admin1", "role": "viewer"}]},
    ]}))
    for role, says in ((None, "WITHOUT A ROLE: 1 "), ("OWNER", "")):
        g = _project_world()
        g.put("organizations", ORG)
        if role is None:
            del g.edges[("permission", "users", "hk", "apps", "kb-1")]
        _runs_on(g, monkeypatch)
        assert await leftover_memberships._main(["--org", ORG, "--projects", str(file)]) == 0
        err = capsys.readouterr().err
        assert err.startswith(says) and bool(err) is bool(says)


def _project_world(creator: str = "admin1") -> FakeGraph:
    """``kb-1`` holds the files of a project ``u1`` owns again; ``hk`` got it as the project's owner in between."""
    g = _world()
    g.put("users", "ek", userId="editor", orgId=ORG)
    g.docs["apps"]["kb-1"].update(isHidden=True, createdBy=creator, updatedAtTimestamp=5)
    for key in [("permission", "users", "uk", "apps", "kb-1"), ("userAppRelation", "users", "uk", "apps", "kb-1")]:
        del g.edges[key]
    g.link("permission", "users", "hk", "apps", "kb-1", role="OWNER")
    return g


def _projects(*members: dict, owner: str = "u1", at: int = 10, org: str = ORG) -> dict:
    return read_projects(org, json.dumps({"org": org, "at": at, "projects": [{"collection": "kb-1", "owner": owner, "members": list(members)}]}))


def _role(g: FakeGraph, user: str) -> str | None:
    return (g.edge("permission", "users", user, "apps", "kb-1") or {}).get("role")


@pytest.mark.parametrize("creator", ["admin1", "editor"])
@pytest.mark.parametrize(("member", "role"), [(None, None), ("editor", "WRITER"), ("viewer", "READER")])
async def test_a_projects_collection_goes_to_the_projects_owner(creator: str, member: str | None, role: str | None) -> None:
    g = _project_world(creator)
    if creator == "editor":
        g.link("permission", "users", "ek", "apps", "kb-1", role="OWNER")
        g.link("userAppRelation", "users", "ek", "apps", "kb-1", isExternalUser=False)
    projects = _projects({"type": "user", "id": "editor", "role": "editor"}, *([{"type": "user", "id": "admin1", "role": member}] if member else []))
    before = dict(g.edges)
    dry = await remove_leftover_memberships(g, ORG, projects=projects)  # type: ignore[arg-type]
    assert g.edges == before and g.docs["apps"]["kb-1"]["createdBy"] == creator
    assert {"collection": "kb-1", "from": "hk", "to": "uk", "role": role} in dry["given_to_project_owner"]
    assert dry["found"] == []

    await remove_leftover_memberships(g, ORG, apply=True, projects=projects)  # type: ignore[arg-type]
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"
    assert (_role(g, "uk"), _is_member(g, "uk")) == ("OWNER", True)
    assert (_role(g, "hk"), _is_member(g)) == (role, False)
    if creator == "editor":
        assert (_role(g, "ek"), _is_member(g, "ek")) == ("WRITER", False)
    after = dict(g.edges)
    again = await remove_leftover_memberships(g, ORG, apply=True, projects=projects)  # type: ignore[arg-type]
    assert (again["given_to_project_owner"], again["found"], again["unclear"]) == ([], [], []) and g.edges == after


@pytest.mark.parametrize("owner_role", ["OWNER", None])
async def test_the_dry_run_of_a_collection_an_editor_made_lists_what_apply_removes_and_never_the_projects_owner(owner_role: str | None) -> None:
    lists = []
    for apply in (False, True):
        g = _project_world("editor")
        for user in ("ek", "uk"):
            g.link("userAppRelation", "users", user, "apps", "kb-1", isExternalUser=False)
        g.link("permission", "users", "ek", "apps", "kb-1", role="WRITER")
        g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
        if owner_role:
            g.link("permission", "users", "uk", "apps", "kb-1", role=owner_role)
        projects = _projects({"type": "user", "id": "editor", "role": "viewer"}, {"type": "user", "id": "admin1", "role": "viewer"})
        result = await remove_leftover_memberships(g, ORG, apply=apply, projects=projects)  # type: ignore[arg-type]
        lists.append((result["found"], result["given_to_project_owner"], result["unclear"]))
        assert _is_member(g, "uk") and _is_member(g, "ek") is not apply
        # The role listed is the one that stays: one given to them is not lowered.
        assert _role(g, "ek") == "WRITER"
    assert lists[0] == lists[1] == (
        [{"collection": "kb-1", "user": "hk"}], [{"collection": "kb-1", "from": "ek", "to": "uk", "role": "WRITER"}], [],
    )


async def test_the_limit_holds_for_a_projects_collection_too_which_changes_as_a_whole_or_not() -> None:
    g = _project_world("editor")  # two changes: its creator, and the heir who holds it as owner
    before = dict(g.edges)
    for apply in (False, True):
        result = await remove_leftover_memberships(g, ORG, apply=apply, limit=1, projects=_projects())  # type: ignore[arg-type]
        assert (result["given_to_project_owner"], result["after"], result["finished"], result["collections_checked"]) == ([], None, False, 0)
        assert g.edges == before and g.docs["apps"]["kb-1"]["createdBy"] == "editor"
    g.put("apps", "kb-2", orgId=ORG, type="KB", createdBy="u1")
    g.link("userAppRelation", "users", "hk", "apps", "kb-2", isExternalUser=False)
    result = await remove_leftover_memberships(g, ORG, apply=True, limit=2, projects=_projects())  # type: ignore[arg-type]
    assert (len(result["given_to_project_owner"]), result["found"], result["after"], result["finished"]) == (2, [], "kb-1", False)
    result = await remove_leftover_memberships(g, ORG, apply=True, limit=2, after="kb-1", projects=_projects())  # type: ignore[arg-type]
    assert (result["found"], result["finished"]) == ([{"collection": "kb-2", "user": "hk"}], True)


async def test_the_caches_hear_of_a_removal_also_when_the_store_is_down_right_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    g, people = _world(), AsyncMock()
    del g.edges[("userAppRelation", "users", "uk", "apps", "kb-1")]
    monkeypatch.setattr(leftover_memberships, "notify_principals_changed", people)
    read = g.get_document

    async def get_document(key: str, collection: str, *args: object, **kwargs: object) -> dict | None:
        if not _is_member(g):
            raise ConnectionError("down")
        return await read(key, collection, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(g, "get_document", get_document)
    await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    people.assert_awaited_once_with(ORG, user_ids=["admin1"])


async def test_the_caches_hear_of_a_removal_whose_commit_was_not_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    g, people, records = _world(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(leftover_memberships, "notify_principals_changed", people)
    monkeypatch.setattr(leftover_memberships, "notify_kb_records_changed", records)
    monkeypatch.setattr(g, "commit_transaction", AsyncMock(side_effect=ConnectionError("answer lost")))
    with pytest.raises(ConnectionError, match="answer lost"):
        await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert not _is_member(g)
    people.assert_awaited_with(ORG, user_ids=["admin1"])
    records.assert_awaited_with("kb-1", ORG)


@pytest.mark.parametrize(("why", "projects", "change"), [
    ("project_owner_not_found", _projects(owner="nobody"), None),
    ("project_owner_not_found", _projects(), lambda g: g.docs["users"]["uk"].update(isActive=False)),
    ("project_owner_not_found", _projects(), lambda g: g.docs["users"]["uk"].update(orgId="org-2")),
    ("changed_since_the_file", _projects(at=5), None),
    ("creator_not_found", _projects(), lambda g: g.docs["apps"]["kb-1"].update(createdBy="gone")),
    ("may_edit_through_a_team", _projects({"type": "team", "id": "t", "role": "editor"}), lambda g: g.link("permission", "users", "hk", "teams", "t")),
])
async def test_a_projects_collection_whose_owner_is_unclear_is_only_listed(why: str, projects: dict, change: Callable[[FakeGraph], object] | None) -> None:
    g = _project_world()
    if change:
        change(g)
    before, creator = dict(g.edges), g.docs["apps"]["kb-1"]["createdBy"]
    result = await remove_leftover_memberships(g, ORG, apply=True, projects=projects)  # type: ignore[arg-type]
    assert why in {u["why"] for u in result["unclear"]}
    assert result["given_to_project_owner"] == [] and g.edges == before and g.docs["apps"]["kb-1"]["createdBy"] == creator


async def test_a_projects_file_reaches_no_visible_collection_and_no_other_organization() -> None:
    for change in ({"isHidden": False}, {"orgId": "org-2"}):
        g = _project_world()
        g.docs["apps"]["kb-1"].update(change)
        before = dict(g.edges)
        result = await remove_leftover_memberships(g, ORG, apply=True, projects=_projects())  # type: ignore[arg-type]
        assert result["given_to_project_owner"] == [] and g.edges == before
    for raw in ("", "[]", "{}", json.dumps({"org": "org-2", "at": 1, "projects": []}), json.dumps({"org": ORG, "projects": []})):
        with pytest.raises(ProjectsFileError):
            read_projects(ORG, raw)


@pytest.mark.parametrize("project", [True, False])
async def test_a_removal_clears_the_caches_of_that_person_and_collection(monkeypatch: pytest.MonkeyPatch, project: bool) -> None:
    cleared: list[object] = []

    async def kb_changed(kb_id: str, org_id: str) -> None:
        cleared.append((org_id, kb_id))

    async def people_changed(org_id: str, *, user_ids: list[str]) -> None:
        cleared.extend((org_id, u) for u in user_ids)

    monkeypatch.setattr(leftover_memberships, "notify_kb_records_changed", kb_changed)
    monkeypatch.setattr(leftover_memberships, "notify_principals_changed", people_changed)
    g, projects = (_project_world(), _projects()) if project else (_world(), None)
    await remove_leftover_memberships(g, ORG, projects=projects)  # type: ignore[arg-type]
    assert cleared == []
    await remove_leftover_memberships(g, ORG, apply=True, projects=projects)  # type: ignore[arg-type]
    assert {(ORG, "kb-1"), (ORG, "admin1")} <= set(cleared)


async def test_only_apply_removes_and_only_the_membership_left_over() -> None:
    g = _world()
    before = dict(g.edges)
    found = [{"collection": "kb-1", "user": "hk"}]
    dry = await remove_leftover_memberships(g, ORG)  # type: ignore[arg-type]
    assert (dry["applied"], dry["found"], dry["removed"], dry["finished"]) == (False, found, 0, True)
    assert g.edges == before

    done = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert (done["found"], done["removed"], done["kept"]) == (found, 1, {"creator": 1})
    assert set(before) - set(g.edges) == {("userAppRelation", "users", "hk", "apps", "kb-1")}
    assert (await remove_leftover_memberships(g, ORG, apply=True))["found"] == []  # type: ignore[arg-type]


async def test_a_collection_that_became_theirs_just_before_the_removal_is_left_alone() -> None:
    g = _world()
    g.in_transaction = lambda: g.docs["apps"]["kb-1"].update(createdBy="admin1")
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert (result["removed"], result["found"], result["kept"]["changed_meanwhile"]) == (0, [], 1) and _is_member(g)


async def test_other_organizations_and_other_connectors_are_left_alone() -> None:
    g = _world()
    g.put("apps", "kb-2", orgId="org-2", type="KB", createdBy="other")
    g.put("apps", "drive", orgId=ORG, type="DRIVE", createdBy="u1")
    for app in ("kb-2", "drive"):
        g.link("userAppRelation", "users", "hk", "apps", app, isExternalUser=False)
    await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert _is_member(g, kb="kb-2") and _is_member(g, kb="drive") and not _is_member(g)


async def test_a_run_stops_at_its_limit_and_goes_on_after_the_printed_collection() -> None:
    g = _world()
    for kb in ("kb-2", "kb-3"):
        g.put("apps", kb, orgId=ORG, type="KB", createdBy="u1")
        g.link("userAppRelation", "users", "hk", "apps", kb, isExternalUser=False)
    first = await remove_leftover_memberships(g, ORG, limit=2)  # type: ignore[arg-type]
    assert ([f["collection"] for f in first["found"]], first["after"], first["finished"]) == (["kb-1", "kb-2"], "kb-2", False)
    rest = await remove_leftover_memberships(g, ORG, limit=2, after=first["after"])  # type: ignore[arg-type]
    assert ([f["collection"] for f in rest["found"]], rest["finished"]) == (["kb-3"], True)


async def _half_restored() -> tuple[FakeGraph, FakeKv]:
    """``u1`` was removed and is active again, but nothing came back from ``admin1``."""
    g, kv = _world(), FakeKv({})
    g.docs["apps"]["kb-1"].update(name="Files", updatedAtTimestamp=3)
    for user in ("uk", "hk"):
        g.docs["users"][user]["isActive"] = True
    del g.edges[("userAppRelation", "users", "hk", "apps", "kb-1")]

    async def record(items: list[dict]) -> None:
        await record_handover(g, kv, ORG, "u1", heir_user_id="admin1", heir_key="hk", items=items)

    await transfer_user_ownership(g, ORG, user_key="uk", user_id="u1", heir_user_id="admin1", record=record)
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1"
    return g, kv


async def test_an_ordinary_collection_that_never_came_back_is_listed_and_given_back_only_with_apply() -> None:
    g, kv = await _half_restored()
    edges = dict(g.edges)
    listed = [{"user": "u1", "items": ["apps/kb-1"]}]
    assert await finish_give_backs(g, kv, ORG) == {"not_given_back": listed, "given_back": 0}
    assert g.edges == edges
    assert await finish_give_backs(g, kv, ORG, apply=True) == {"not_given_back": [], "given_back": 1}
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1" and not _is_member(g)
    assert g.edge("permission", "users", "hk", "apps", "kb-1") is None
    assert await finish_give_backs(g, kv, ORG, apply=True) == {"not_given_back": [], "given_back": 0}


@pytest.mark.parametrize("who", ["still removed", "of another organization", "recorded by another organization"])
async def test_a_give_back_is_finished_only_for_an_active_person_of_the_organization(who: str) -> None:
    g, kv = await _half_restored()
    if who == "still removed":
        g.docs["users"]["uk"]["isActive"] = False
    elif who == "of another organization":
        g.docs["users"]["uk"]["orgId"] = "org-2"
    else:
        kv.keys[handover_key("org-2", "u1")] = kv.keys.pop(handover_key(ORG, "u1"))
    records, edges = dict(kv.keys), dict(g.edges)
    assert await finish_give_backs(g, kv, ORG, apply=True) == {"not_given_back": [], "given_back": 0}
    assert kv.keys == records and g.edges == edges and g.docs["apps"]["kb-1"]["createdBy"] == "admin1"


async def test_one_person_whose_give_back_fails_is_named_and_the_run_does_not_end_as_a_finished_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    g, kv = await _half_restored()
    g.put("organizations", ORG)
    monkeypatch.setattr(leftover_memberships, "_clear_caches_of_other_services", AsyncMock())
    g.update_node_fields_if_match = AsyncMock(side_effect=ConnectionError("down"))  # type: ignore[method-assign]
    _runs_on(g, monkeypatch, kv)
    assert await leftover_memberships._main(["--org", ORG, "--apply"]) == 3
    out, err = capsys.readouterr()
    assert json.loads(out)["not_given_back"] == [{"user": "u1", "items": ["apps/kb-1"], "error": "ConnectionError"}]
    assert err.startswith("NOT GIVEN BACK: 1 ")


def test_it_names_one_organization_and_is_a_dry_run_unless_told() -> None:
    args = build_parser().parse_args(["--org", ORG])
    assert args.apply is False and args.limit == 100 and args.projects is None
    for argv in ([], ["--org", ORG, "--limit", "0"]):
        with pytest.raises(SystemExit):
            build_parser().parse_args(argv)


def test_nothing_in_the_application_starts_it() -> None:
    users = [
        str(p.relative_to(APP)) for p in APP.rglob("*.py")
        if "leftover_memberships" in p.read_text(encoding="utf-8-sig") and p.name != "leftover_memberships.py"
    ]
    assert users == []
