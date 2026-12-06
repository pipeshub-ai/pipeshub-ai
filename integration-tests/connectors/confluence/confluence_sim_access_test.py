# pyright: ignore-file

"""Who can open what: Confluence Cloud against the simulator, many people at once.

One site and one connector for the module; the tests change the site in turn and sync incrementally, and after
every sync each of the probed people (confluence_sim_world.py, ``ROLES``) opens every record and is compared with
the simulator's per-person answer. Run in order: each test starts from what the one before it left.
"""

from __future__ import annotations

import pytest

from connectors.confluence import confluence_sim as sim
from connectors.confluence import confluence_sim_world as cw

# No ``integration`` marker: dispatch only, so the core shard must not collect these.
pytestmark = [pytest.mark.confluence_sim, pytest.mark.asyncio(loop_scope="session")]


def _ids(world: cw.ConfluenceSimWorld, *keys: str) -> set[str]:
    return {world.site.ids[k] for k in keys}


def _account_id(world: cw.ConfluenceSimWorld, role: str) -> str:
    return world.site.people[role]["account_id"]


async def test_csim_acc_001_first_sync_parity(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """Group-only, direct-only, restriction-named, no-product-access, guest, disabled, pinned, sync account,
    the connector's creator and a PipesHub user who is not on the site: each opens exactly what Confluence lets them read."""
    w = confluence_site_world
    await w.start()
    assert len(w.accounts) >= 15
    # The cases mean something only if the source really tells these people apart.
    assert _ids(w, "g_page", "g_child", "att_g") <= w.readable("group_a")
    assert not _ids(w, "g_page") & w.readable("plain_one")
    assert _ids(w, "d_page") <= w.readable("direct") and not _ids(w, "g_page") & w.readable("direct")
    assert _ids(w, "restricted", "restricted_child", "att_restricted") <= w.readable("restricted_user")
    assert not _ids(w, "restricted") & w.readable("plain_one")
    assert _ids(w, "group_restricted") <= w.readable("restricted_group")
    for role in ("no_product", "disabled_before", "inactive_in_site", "outsider"):
        assert not w.readable(role), role
    await w.assert_matches_source("CSIM-ACC-001 first sync")


async def test_csim_acc_002_space_permission_granted_then_revoked(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """A space grant to a person and one to a new group reach their records; revoking both takes them away."""
    w, key = confluence_site_world, confluence_site_world.site.keys
    group = sim.create_group(f"it-cs-late-{w.site.tag.lower()}", [_account_id(w, "plain_two")])
    user_grant = cw.grant(key["D"], user=_account_id(w, "plain_one"))
    group_grant = cw.grant(key["G"], group=group)
    assert _ids(w, "d_page") <= w.readable("plain_one") and _ids(w, "g_page") <= w.readable("plain_two")
    await w.sync()
    await w.assert_matches_source("CSIM-ACC-002 granted")
    cw.revoke(key["D"], user_grant)
    cw.revoke(key["G"], group_grant)
    cw.revoke(key["D"], w.site.permission["direct_revoked"])
    assert not _ids(w, "d_page") & (w.readable("plain_one") | w.readable("direct_revoked"))
    await w.sync()
    await w.assert_matches_source("CSIM-ACC-002 revoked")


async def test_csim_acc_003_group_membership(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """One person joins the group that opens a space, another leaves it."""
    w = confluence_site_world
    cw.add_member(w.site.groups["a"], _account_id(w, "joiner"))
    cw.remove_member(w.site.groups["a"], _account_id(w, "group_removed"))
    assert _ids(w, "g_page") <= w.readable("joiner") and not _ids(w, "g_page") & w.readable("group_removed")
    await w.sync()
    await w.assert_matches_source("CSIM-ACC-003 membership")


async def test_csim_acc_004_move_under_restriction_and_new_child(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """An open page moved under a restricted one, and a new page created there, take the parent's readers."""
    w = confluence_site_world
    sim.move_page(w.site.ids["movable"], w.site.ids["restricted"])
    w.site.page("restricted_new", "O", parent="restricted")
    assert not _ids(w, "movable", "restricted_new") & w.readable("plain_one")
    await w.sync()
    await w.assert_matches_source("CSIM-ACC-004 under a restriction")


async def test_csim_acc_005_disabled_accounts(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """Accounts disabled after the first sync (group member, direct grant, named on a restriction) lose everything
    on the next incremental sync, and one enabled again gets it back."""
    w = confluence_site_world
    roles = ("disabled_group", "disabled_direct", "disabled_restricted")
    for role in roles:
        assert w.readable(role), f"{role} could read nothing before: the case proves nothing"
        cw.deactivate(_account_id(w, role))
        assert not w.readable(role)
    await w.sync()
    await w.assert_matches_source("CSIM-ACC-005 disabled")
    cw.deactivate(_account_id(w, "disabled_group"), "enable")
    await w.sync()
    await w.assert_matches_source("CSIM-ACC-005 enabled again")


@pytest.mark.xfail(strict=True, reason=(
    "PipesHub bug: a deleted account keeps its own space grants. It has no groups (so no status) and no e-mail, and "
    "the user search still lists its accountId, so nothing withdraws the stored user (confluence_cloud/connector.py "
    "_withdraw_users_gone_from_source, _withdraw_inactive_app_users). Whether a real site lists deleted accounts "
    "is not verified"))
async def test_csim_acc_006_deleted_account(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """A deleted account loses what its group and its own space grant gave it."""
    w = confluence_site_world
    assert _ids(w, "d_page", "g_page") <= w.readable("deleted")
    cw.deactivate(_account_id(w, "deleted"), "delete")
    assert not w.readable("deleted")
    await w.sync()
    await _only(w, "deleted", "CSIM-ACC-006 deleted account")


async def test_csim_acc_007_space_deleted(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    """A deleted space takes its records with it."""
    w = confluence_site_world
    sim.delete_space(w.site.keys["G"])
    w.site.gone.update(k for k, s in w.site.space_of.items() if s == "G")
    await w.sync()
    # The deleted account's leftover grant is CSIM-ACC-006's.
    await w.assert_matches_source("CSIM-ACC-007 space deleted", allow=lambda p: p.get("who") == "deleted")


async def _only(w: cw.ConfluenceSimWorld, role: str, label: str) -> None:
    """Judge one person: the tests below leave a known difference behind for theirs."""
    await w.assert_matches_source(label, allow=lambda p: p.get("who") != role)


@pytest.mark.xfail(strict=True, reason=(
    "PipesHub bug: a disabled account that is also out of every group keeps its own space grants. The connector "
    "learns account status only from group member lists (confluence_cloud/connector.py _fetch_group_members, "
    "_withdraw_inactive_app_users), and the user search carries none"))
async def test_csim_acc_008_offboarded_account(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    w = confluence_site_world
    offboarded = _account_id(w, "offboarded")
    assert _ids(w, "d_page") <= w.readable("offboarded")
    cw.deactivate(offboarded)
    for group in cw.groups_of(offboarded):
        cw.remove_member(group, offboarded)
    assert not w.readable("offboarded")
    await w.sync()
    await _only(w, "offboarded", "CSIM-ACC-008 disabled and out of every group")


@pytest.mark.xfail(strict=True, reason=(
    "PipesHub gap: an active person without Confluence access keeps their own space grants. The connector assumes "
    "the user search leaves such a person out (confluence_cloud/connector.py _withdraw_users_gone_from_source); "
    "the simulator lists them. Not verified against a real site"))
async def test_csim_acc_009_lost_product_access(confluence_site_world: cw.ConfluenceSimWorld) -> None:
    w = confluence_site_world
    lost = _account_id(w, "lost_access")
    assert _ids(w, "d_page") <= w.readable("lost_access")
    for group in cw.groups_of(lost):
        cw.remove_member(group, lost)
    assert not w.readable("lost_access")
    await w.sync()
    await _only(w, "lost_access", "CSIM-ACC-009 no product access")
