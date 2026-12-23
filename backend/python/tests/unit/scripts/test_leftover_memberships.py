"""The operator command that removes collection memberships nothing explains: every normal access keeps its membership,
it changes nothing without ``--apply``, stays inside its organization and limit, and nothing starts it by itself."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.scripts import leftover_memberships
from app.scripts.leftover_memberships import build_parser, remove_leftover_memberships
from tests.unit.services.principal_lifecycle.support import FakeGraph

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


NORMAL: dict[str, tuple[str, Callable[[FakeGraph], object]]] = {
    "created it": ("creator", lambda g: g.docs["apps"]["kb-1"].update(createdBy="admin1")),
    "created it, stored by graph key": ("creator", lambda g: g.docs["apps"]["kb-1"].update(createdBy="hk")),
    **{f"own {role}": ("permission", lambda g, role=role: g.link("permission", "users", "hk", "apps", "kb-1", role=role))
       for role in ("OWNER", "ORGANIZER", "WRITER", "COMMENTER", "READER")},
    "team": ("permission", lambda g: _in_group(g, "teams", ("apps", "kb-1"))),
    "group": ("permission", lambda g: _in_group(g, "groups", ("apps", "kb-1"))),
    "role": ("permission", lambda g: _in_group(g, "roles", ("apps", "kb-1"))),
    "organization": ("permission", lambda g: g.link("permission", "organizations", ORG, "apps", "kb-1", role="READER")),
    "team with a membership": ("permission", _team_member),
    "access limit": ("access_limit", lambda g: g.docs["apps"]["kb-1"].update(accessLimit="team")),
    "outside collaborator": ("outside_collaborator", lambda g: g.link("userAppRelation", "users", "hk", "apps", "kb-1", isExternalUser=True)),
    "source system": ("from_a_source_system", lambda g: g.link("userAppRelation", "users", "hk", "apps", "kb-1", sourceUserId="s1")),
    "grant on a file": ("grant_inside", _record_grant),
    "no known creator": ("no_known_creator", lambda g: g.docs["apps"]["kb-1"].pop("createdBy")),
    "user of another organization": ("not_a_known_user_of_the_organization", lambda g: g.docs["users"]["hk"].update(orgId="org-2")),
    "unknown user": ("not_a_known_user_of_the_organization", lambda g: g.docs["users"].pop("hk")),
}


@pytest.mark.parametrize("kind", NORMAL)
async def test_a_membership_with_normal_access_beside_it_is_never_removed(kind: str) -> None:
    g = _world()
    reason, give = NORMAL[kind]
    give(g)
    before = dict(g.edges)
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert (result["found"], result["removed"]) == ([], 0)
    assert result["kept"][reason] >= 1
    assert g.edges == before


async def test_only_apply_removes_and_only_the_unexplained_membership() -> None:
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


async def test_a_permission_given_just_before_the_removal_keeps_it() -> None:
    g = _world()
    g.in_transaction = lambda: g.link("permission", "users", "hk", "apps", "kb-1", role="READER")
    result = await remove_leftover_memberships(g, ORG, apply=True)  # type: ignore[arg-type]
    assert (result["removed"], result["found"], result["kept"]["permission"]) == (0, [], 1) and _is_member(g)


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


def test_it_names_one_organization_and_is_a_dry_run_unless_told() -> None:
    args = build_parser().parse_args(["--org", ORG])
    assert args.apply is False and args.limit == 100
    for argv in ([], ["--org", ORG, "--limit", "0"]):
        with pytest.raises(SystemExit):
            build_parser().parse_args(argv)


def test_nothing_in_the_application_starts_it() -> None:
    users = [
        str(p.relative_to(APP)) for p in APP.rglob("*.py")
        if "leftover_memberships" in p.read_text(encoding="utf-8-sig") and p.name != "leftover_memberships.py"
    ]
    assert users == []
