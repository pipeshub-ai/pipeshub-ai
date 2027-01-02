"""A branch switch that removes a folder subtree, then a switch back, with the trash on.

The switch away puts the subtree's files and its emptied folders in the trash; the switch back must bring both back
(the same records, live, readable by the same people), not only the files.
"""

import pytest

BRANCH = "slim"
GONE = ("src/util/helpers.py", "src/util/deep/more.py")
# The QA shape: a whole top-level tree of 20 folders goes with the branch.
GEN = {f"services/s{i % 20:02d}/g{i:04d}.py": f"def g{i:04d}():\n    return {i}\n" for i in range(40)}


def tree(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/tree/HEAD/{path}"


def blob(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/blob/HEAD/{path}"


async def _switch_away_and_back(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"src/util/deep/more.py": "def m():\n    return 2\n", **GEN})
    gl.add_branch(p, BRANCH)
    gl.commit(p, dict.fromkeys((*GONE, *GEN)), branch=BRANCH, message="drop util and services")
    folders = [tree(p, "src/util"), tree(p, "src/util/deep"), tree(p, "services"),
               *(tree(p, f"services/s{i:02d}") for i in range(20))]
    await world.sync()
    before = await world.live_docs()
    readers = {e: await world.visible_to(e) for e in world.users}
    assert all(f in before for f in folders)

    world.set_branch(BRANCH)
    await world.sync()
    on_branch = await world.live_docs()
    assert not any(f in on_branch for f in folders)

    world.set_branch(None)
    await world.sync()
    after = await world.live_docs()
    trashed = {d["externalRecordId"] for d in await world.record_docs() if d.get("isDeleted")}
    assert not trashed & {*folders, *(blob(p, g) for g in (*GONE, *GEN))}, sorted(trashed)
    for f in [*folders, *(blob(p, g) for g in (*GONE, *GEN))]:
        assert f in after, f
        assert after[f]["id"] == before[f]["id"], f  # restored, not written anew
        for email, seen in readers.items():
            assert (f in await world.visible_to(email)) == (f in seen), (email, f)
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.parametrize("trash", [True], ids=["trash-on"])
async def test_switch_back_restores_the_folders_of_a_removed_subtree(world, org) -> None:
    await _switch_away_and_back(world, org)


@pytest.mark.git
@pytest.mark.parametrize("trash", [True], ids=["trash-on"])
async def test_switch_back_restores_the_folders_of_a_removed_subtree_git(world, org) -> None:
    await _switch_away_and_back(world, org)
