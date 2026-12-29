"""Everything that leaves GitLab or the sync's scope must leave PipesHub, and nothing
else may be removed. Runs with the trash (soft delete) off and on."""

import contextlib

import pytest

from app.connectors.sources.gitlab import constants as gl_constants
from app.connectors.sources.gitlab import deleted_work_items as deletions
from tests.integration.gitlab_simulated.helpers import ends, fail, pid

BOTH_TRASH_MODES = True


async def _sync_past_the_zero_hold(world, title: str) -> None:
    """The project's last issue was deleted, so GitLab counts 0: each sync keeps the issue and reports it,
    up to 23h50 after the first; the first sync past 24 hours looks it up and says it is now removed, and the next,
    15 minutes later, removes it by the second 404. The check's clock is moved to times taken around the first sync,
    so how long a sync takes cannot move a sync across the 24-hour line."""
    def jump_to(ms: int) -> None:
        world.check_offset_ms += ms - deletions.SYSTEM_CLOCK.now_ms()

    async def held() -> None:
        err = await world.sync(expect_error=True)
        assert "lists no issues" in str(err), err
        assert title in await world.names("TICKET")

    hold_ms = gl_constants.DELETION_ZERO_HOLD_S * 1000
    start = deletions.SYSTEM_CLOCK.now_ms()             # the hold's clock starts in the first sync, no earlier ...
    await held()
    end = deletions.SYSTEM_CLOCK.now_ms()               # ... and no later than this
    jump_to(start + hold_ms - 600_000)
    await held()
    jump_to(end + hold_ms + 1000)
    err = await world.sync(expect_error=True)
    assert "has listed no issues" in str(err) and "for 24 hours" in str(err), err
    assert title in await world.names("TICKET")
    world.check_offset_ms += gl_constants.DELETION_LAG_S * 1000
    await world.sync()
    assert title not in await world.names("TICKET")


async def test_deleted_issue_is_removed(world, org) -> None:
    gl, p = world.gl, org["project"]
    keep = gl.add_issue(p, "Keep", author=org["dev"])
    gone = gl.add_issue(p, "Delete me", author=org["dev"])
    await world.sync()
    gone.deleted = True
    await world.sync_confirmed()                        # two 404s 15 minutes apart
    assert await world.names("TICKET") == [keep.title]
    diff = await world.diff()
    assert diff.clean(), diff


async def test_deleted_merge_request_is_removed(world, org) -> None:
    gl, p = world.gl, org["project"]
    keep = gl.add_mr(p, "Keep", author=org["dev"])
    gone = gl.add_mr(p, "Delete me", author=org["dev"])
    await world.sync()
    gone.deleted = True
    await world.sync_confirmed()                        # two 404s 15 minutes apart
    assert await world.names("PULL_REQUEST") == [keep.title]
    diff = await world.diff()
    assert diff.clean(), diff


async def test_issue_moved_to_another_project_keeps_the_closed_original(world, org) -> None:
    """GitLab keeps the original, closed, with ``moved_to_id``; it is still readable there."""
    gl, p = world.gl, org["project"]
    other = gl.add_project(org["group"], "elsewhere")
    issue = gl.add_issue(p, "Moves", author=org["dev"])
    await world.sync()
    copy = gl.add_issue(other, "Moves", author=org["dev"])
    issue.state, issue.moved_to_id = "closed", copy.id
    gl.touch(issue)
    await world.sync()
    assert await world.names("TICKET") == ["Moves"]
    diff = await world.diff()
    assert diff.clean(), diff


async def test_deleted_project_is_removed(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    gl.add_mr(p, "MR", author=org["dev"])
    await world.sync()
    p.deleted = True
    await world.sync()
    diff = await world.diff(check_missing=False)
    assert not diff.stale, diff


async def test_lost_access_to_the_project_removes_it(world, org) -> None:
    """The sync account is removed from the group: GitLab answers 404 for the project,
    so nobody may keep reading it through PipesHub."""
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    del org["group"].members[org["admin"].id]
    await world.sync()
    visible = set()
    for email in world.users:
        visible |= await world.visible_to(email)
    assert not visible, f"still readable after access was lost: {len(visible)} record(s)"


async def test_selecting_a_different_project_removes_the_old_one(world, org) -> None:
    gl, p = world.gl, org["project"]
    other = gl.add_project(org["group"], "gadgets", members={org["dev"]: 30}, files={"g.py": "g\n"})
    gl.add_issue(p, "Old project issue", author=org["dev"])
    await world.sync()
    world.select(other)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.parametrize("refused", ["issues", "merge_requests", "members/all", ""])
async def test_the_old_project_goes_whatever_the_newly_selected_one_answers(world, org, refused) -> None:
    """A full sync that could not read a part of the new project unlinks nothing, so it cannot be left to that."""
    gl, p = world.gl, org["project"]
    other = gl.add_project(org["group"], "gadgets", members={org["dev"]: 30}, files={"g.py": "g\n"})
    gl.add_issue(p, "Old project issue", author=org["dev"])
    await world.sync()
    assert await world.visible_to(org["rita"].email)
    p.members.pop(org["rita"].id, None)
    world.select(other)
    # The project itself is asked for by its path and by its id, any part of it by its id.
    def of_other(method: str, where: str, _query: dict[str, str]) -> bool:
        if refused:
            return method == "GET" and where.endswith(f"/projects/{other.id}/{refused}")
        return method == "GET" and where.replace("%2F", "/").endswith((f"/projects/{other.id}", f"/projects/{other.path_with_namespace}"))

    fail(world, of_other, 403, times=999)

    await world.sync(expect_error=bool(refused))
    await world.sync(expect_error=bool(refused))

    left = [d["recordName"] for d in await world.record_docs() if not d.get("isDeleted") and str(d.get("externalGroupId")).split("-")[0] == str(p.id)]
    assert not left, f"of the project that is not selected any more: {left}"
    assert not await world.visible_to(org["rita"].email)


async def test_deleted_file_and_emptied_folder_are_removed(world, org) -> None:
    gl, p = world.gl, org["project"]
    await world.sync()
    gl.commit(p, {"src/util/helpers.py": None})
    await world.sync()
    docs = await world.live_docs()
    assert f"/{p.path_with_namespace}/-/blob/HEAD/src/util/helpers.py" not in docs
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.xfail(strict=True, reason="not fixed (low): the upload stays downloadable on GitLab "
                   "for the project's readers, and removing it safely needs to know whether another issue links it")
async def test_attachment_removed_from_the_issue_is_removed(world, org) -> None:
    gl, p = world.gl, org["project"]
    href = gl.add_upload(p, "spec.pdf", b"%PDF-1.4 secret plan")
    issue = gl.add_issue(p, "With file", author=org["dev"], description=f"see [spec]({href})")
    await world.sync()
    assert any("/uploads/" in k for k in await world.by_type("FILE"))
    issue.description = "the file is gone"
    gl.touch(issue)
    await world.sync()
    diff = await world.diff()
    assert not diff.stale, diff


async def test_attachments_of_a_deleted_issue_are_removed(world, org) -> None:
    gl, p = world.gl, org["project"]
    href = gl.add_upload(p, "notes.txt", b"private notes")
    gone = gl.add_issue(p, "Has file", author=org["dev"], description=f"[n]({href})")
    await world.sync()
    gone.deleted = True
    await _sync_past_the_zero_hold(world, "Has file")
    diff = await world.diff()
    assert not diff.stale, diff


async def test_renamed_project_keeps_one_copy_of_each_file(world, org) -> None:
    """Code records are keyed by the project's path. After a rename the next sync must
    neither duplicate the files nor keep deleted ones under the old path."""
    gl, p = world.gl, org["project"]
    await world.sync()
    old = p.path_with_namespace
    p.old_paths.append(old)
    p.path = "widgets-renamed"
    gl.commit(p, {"src/app.py": "print('after rename')\n", "README.md": None})
    await world.sync()
    diff = await world.diff()
    assert not diff.stale, diff
    files = await world.by_type("CODE_FILE")
    by_name: dict[str, int] = {}
    for d in files.values():
        by_name[d["recordName"]] = by_name.get(d["recordName"], 0) + 1
    assert all(n == 1 for n in by_name.values()), by_name


async def test_project_renamed_under_a_dotted_namespace_keeps_syncing(world, org) -> None:
    """gitlab.com answers the old path of a project renamed under a namespace with a dot
    with a redirect that ends in 404 (seen live). The project still exists under its id:
    it must keep syncing, and a member removed meanwhile must lose access."""
    gl, p = world.gl, org["project"]
    org["group"].path = "acme.labs"
    world.configure(p)
    gl.add_issue(p, "Kept issue", author=org["dev"])
    await world.sync()
    p.old_paths.append(p.path_with_namespace)
    p.path = "widgets-renamed"
    del p.members[org["rita"].id]
    gl.commit(p, {"src/app.py": None})
    await world.sync()
    assert await world.names("TICKET") == ["Kept issue"], "the renamed project was removed from PipesHub"
    diff = await world.diff()
    assert diff.clean(), diff


async def test_project_transferred_to_another_group(world, org) -> None:
    """Transferred to a group the old group's members are not in: they lose access."""
    gl, p = world.gl, org["project"]
    secure = gl.add_group("secure", members={org["admin"]: 50})
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    p.old_paths.append(p.path_with_namespace)
    p.namespace = secure
    await world.sync()
    diff = await world.diff()
    assert not diff.over and not diff.stale, diff


async def test_exclude_path_added_later_removes_those_files(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"docs/guide.md": "# guide\n"})
    await world.sync()
    world.set_sync_filter("exclude_paths", ["docs/"])
    await world.sync()
    docs = await world.live_docs()
    reachable = set()
    for email in world.users:
        reachable |= await world.visible_to(email)
    assert f"/{p.path_with_namespace}/-/blob/HEAD/docs/guide.md" not in (set(docs) & reachable)


async def test_what_is_changed_after_the_end_date_of_the_modified_filter_goes(world, org) -> None:
    """The change may be the one that took the issue from somebody."""
    gl, p = world.gl, org["project"]
    upload = gl.add_upload(p, "spec.txt", b"spec")
    leaves = gl.add_issue(p, "Leaves", author=org["dev"], description=f"[spec]({upload})")
    changes = gl.add_mr(p, "Changes", author=org["dev"])
    gl.add_issue(p, "Stays", author=org["dev"])
    gl.clock.advance(3600)
    world.set_sync_filter("modified", {"start": None, "end": int(gl.clock.t * 1000)}, operator="is_before", type_="datetime")
    await world.sync()
    assert await world.names("TICKET") == ["Leaves", "Stays"] and await world.names("FILE") and await world.names("PULL_REQUEST")
    gl.clock.advance(3600)
    leaves.confidential = True
    for item in (leaves, changes):
        gl.touch(item)

    await world.sync()

    assert await world.names("TICKET") == ["Stays"]
    assert not await world.names("PULL_REQUEST")
    assert "spec.txt" not in await world.names("FILE")
    diff = await world.diff(check_missing=False)
    assert diff.clean(), diff


async def test_a_failed_issue_listing_removes_nothing(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Stays", author=org["dev"])
    gl.add_mr(p, "Stays too", author=org["dev"])
    await world.sync()
    fail(world, ends(f"{pid(p)}/issues"), status=502, times=50)
    fail(world, ends(f"{pid(p)}/merge_requests"), status=502, times=50)
    with contextlib.suppress(Exception):
        await world.sync()
    world.gl.faults.clear()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_a_full_sync_whose_issue_listing_fails_hides_nothing(world, org) -> None:
    """A full sync (after a filter change) unlinks whatever it did not see. A listing
    that failed did not see anything, and must not cost anyone access."""
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Stays", author=org["dev"])
    await world.sync()
    fail(world, ends(f"{pid(p)}/issues"), status=502, times=50)
    with contextlib.suppress(Exception):
        await world.sync(full=True)
    world.gl.faults.clear()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_a_full_sync_with_a_revoked_token_hides_nothing(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Stays", author=org["dev"])
    gl.add_mr(p, "Stays too", author=org["dev"])
    await world.sync()
    gl.sync_token.revoked = True
    with contextlib.suppress(Exception):
        await world.sync(full=True)
    gl.sync_token.revoked = False
    diff = await world.diff()
    assert diff.clean(), diff


async def test_the_trash_is_on_only_when_the_world_asks_for_it(world, org, trash) -> None:
    """The flag is on by default, so a world that is not asked for the trash must write it off."""
    from app.services.featureflag.platform_settings import is_soft_delete_enabled

    await world.sync()
    assert await is_soft_delete_enabled(world.config_service) is trash


@pytest.mark.parametrize("kind", ["issue", "merge_request"])
async def test_deletions_are_found_when_gitlab_gives_no_total(world, org, kind) -> None:
    """Above its cap GitLab sends no ``X-Total``; the check must not depend on it."""
    gl, p = world.gl, org["project"]
    add = gl.add_issue if kind == "issue" else gl.add_mr
    record_type = "TICKET" if kind == "issue" else "PULL_REQUEST"
    items = [add(p, f"Item {i}", author=org["dev"]) for i in range(6)]
    gl.behaviour.x_total_cap = 3
    await world.sync()
    items[2].deleted = True
    await world.sync_confirmed()
    assert sorted(await world.names(record_type)) == sorted(i.title for i in items if not i.deleted)
    diff = await world.diff()
    assert diff.clean(), diff


async def test_moves_and_hidden_items_are_reconciled(world, org) -> None:
    gl, p = world.gl, org["project"]
    other = gl.add_project(org["group"], "elsewhere")
    keep = gl.add_issue(p, "Keep", author=org["dev"])
    gone = gl.add_issue(p, "Delete me", author=org["dev"])
    await world.sync()
    gl.add_issue(p, "Moved in", author=org["dev"])      # arrives with an old creation time elsewhere
    gone.deleted = True
    await world.sync_confirmed()                        # two 404s 15 minutes apart
    assert sorted(await world.names("TICKET")) == ["Keep", "Moved in"]
    keep.deleted = True                                 # hidden for a while: GitLab answers 404 for it, then shows it
    await world.sync_confirmed()
    assert await world.names("TICKET") == ["Moved in"]
    keep.deleted = False
    for _ in range(2):
        await world.sync()
    assert sorted(await world.names("TICKET")) == ["Keep", "Moved in"]
    assert other is not None
    diff = await world.diff()
    assert diff.clean(), diff


async def test_a_trashed_item_comes_back_when_gitlab_shows_it(world, org, trash) -> None:
    gl, p = world.gl, org["project"]
    issue = gl.add_issue(p, "Hidden for a while", author=org["dev"])
    await world.sync()
    before = {d["recordName"]: d["_key"] for d in (await world.by_type("TICKET")).values()}
    issue.deleted = True                                # hidden for a while: GitLab answers 404 for it and counts 0
    await _sync_past_the_zero_hold(world, "Hidden for a while")
    assert await world.names("TICKET") == []
    issue.deleted = False
    for _ in range(2):
        await world.sync()
    after = {d["recordName"]: d["_key"] for d in (await world.by_type("TICKET")).values()}
    assert sorted(after) == ["Hidden for a while"]
    if trash:
        assert after == before                          # the same record is restored
    diff = await world.diff()
    assert diff.clean(), diff
