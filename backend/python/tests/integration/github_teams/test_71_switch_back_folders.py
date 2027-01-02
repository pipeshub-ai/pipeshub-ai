"""A branch switch that removes a folder subtree, then a switch back, with the trash on.

The switch away puts the subtree's files and its emptied folders in the trash; the switch back must bring both back
(the same records, live, readable by the same people), not only the files.
"""

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

BOTH_TRASH_MODES = True
BRANCH = "slim"
GEN = {f"services/s{i % 20:02d}/g{i:04d}.py": f"def g{i:04d}():\n    return {i}\n" for i in range(40)}
GEN["src/util/deep/more.py"] = "def m():\n    return 2\n"
FOLDERS = ["services", *(f"services/s{i:02d}" for i in range(20)), "src/util", "src/util/deep"]


async def test_switch_back_restores_the_folders_of_a_removed_subtree(world, org) -> None:
    await _switch_away_and_back(world, org)


@pytest.mark.git_mode
async def test_switch_back_restores_the_folders_of_a_removed_subtree_git(world, org) -> None:
    await _switch_away_and_back(world, org)


async def _switch_away_and_back(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    gh.commit(repo, dict(GEN), "add services")
    repo.branches[BRANCH] = repo.branches[repo.default_branch]
    gh.commit(repo, dict.fromkeys(GEN), "drop services", branch=BRANCH)
    ids = [f"/{repo.id}/tree/{f}" for f in FOLDERS] + [f"/{repo.id}/blob/{p}" for p in GEN]
    await world.sync()
    before = await world.live_docs()
    readers = {e: await world.visible_to(e) for e in world.users}
    assert all(i in before for i in ids), sorted(set(ids) - set(before))

    world.set_branch(BRANCH)
    await world.sync()
    assert not set(ids) & set(await world.live_docs())

    world.set_branch(None)
    await world.sync()
    after = await world.live_docs()
    trashed = {d["externalRecordId"] for d in await world.record_docs() if d.get("isDeleted")}
    assert not trashed & set(ids), sorted(trashed & set(ids))
    for i in ids:
        if world.soft_delete:
            assert after[i]["id"] == before[i]["id"], i  # restored, not written anew
        for email, seen in readers.items():
            assert (i in await world.visible_to(email)) == (i in seen), (email, i)
    diff = await world.diff()
    assert diff.clean(), diff
