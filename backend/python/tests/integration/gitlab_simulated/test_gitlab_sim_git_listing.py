"""The repository is listed and diffed with git; the API path gives the same records.

``@pytest.mark.git`` gives a world whose commits are also real git repositories, served over https as gitlab.com serves them. A run
that lists through git makes no tree call to the GitLab API; ``world.connector.repos.git.mode = "api"`` switches the same world to the API
path, so a test can show that the two paths key every file alike (switching never duplicates or deletes a record).
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.git

# A listing call: a tree read, the GraphQL tree walk, or the ``.gitattributes`` read. (Reading a file's content at index time is not one.)


def blob(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/blob/HEAD/{path}"


def tree(p, path: str) -> str:
    return f"/{p.path_with_namespace}/-/tree/HEAD/{path}"


def listing_calls(world, since: int) -> list[str]:
    """The API calls that listed code: a tree read, a file read or a GraphQL walk."""
    return [
        c.path for c in world.api_calls(since=since)
        if "/repository/tree" in c.path or c.operation == "tree" or c.path.endswith("/files/.gitattributes")
    ]


async def code_ids(world) -> dict[str, str]:
    """External id -> record id of every code file and folder."""
    return {k: d["id"] for k, d in (await world.live_docs()).items() if "/-/" in k}


EDGE = {
    "README.md": "# r\n",
    "src/app.py": "print('hi')\n",
    "src/util/helpers.py": "def h():\n    return 1\n",
    "with space/a b.py": "x = 1\n",
    "hash/#1.py": "y = 2\n",
    "pct/100%.py": "z = 3\n",
    "pct/%2F.txt": "literal\n",
    "emoji/\U0001f600.py": "e = 1\n",
    "deep/" + "/".join(f"d{i}" for i in range(30)) + "/leaf.py": "deep = 1\n",
    "long/" + "n" * 240 + ".py": "long = 1\n",
    "empty/__init__.py": "",
}


async def test_key_parity_edge_world(world, org) -> None:
    """The keys git builds are the keys GitLab's own walk builds, for every kind of name (a switch of paths changes nothing)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, EDGE)
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [], "git listed: no tree call went to the API"
    via_git = await code_ids(world)
    assert blob(p, "pct/100%.py") in via_git and blob(p, "with space/a b.py") in via_git and blob(p, "pct/%2F.txt") in via_git
    assert (await world.diff()).clean()

    world.connector.repos.git.mode = "api"
    since = len(gl.calls)
    await world.sync(full=True)
    assert listing_calls(world, since), "the API path walked the tree"
    via_api = await code_ids(world)
    assert via_api == via_git, "the same ids, on the same records, whichever path listed"


def compares(world, since: int) -> list[str]:
    return [c.path for c in world.api_calls(since=since) if c.path.endswith("/repository/compare")]


@pytest.mark.behaviour(compare_detects_renames=True, compare_detects_edited_renames=True)
async def test_incremental_c1_c2(world, org) -> None:
    """A push of more than a thousand files is an incremental sync: exact moves keep their record ids, an edited rename keeps its id
    through one Compare, and a file turned into a folder (and back) is told from a rename."""
    gl, p = world.gl, org["project"]
    body = "".join(f"line {i}\n" for i in range(40))
    c1 = {f"bulk/f{i:04d}.py": f"v1 = {i}\n" for i in range(1_050)}
    c1 |= {"b.py": "b = 1\n", "Notes.txt": "notes\n", "old_name.py": body, "swap": "a file\n", "dir/x.py": "x = 1\n",
           "gone.py": "gone = 1\n", "same/empty1.py": "", "same/empty2.py": ""}
    gl.commit(p, c1)
    await world.sync()
    before = await code_ids(world)
    assert (await world.diff()).clean()

    c2 = {f"bulk/f{i:04d}.py": f"v2 = {i}\n" for i in range(1_050)}
    c2 |= {"b.py": None, "moved/b.py": "b = 1\n", "Notes.txt": None, "NOTES.txt": "notes\n",
           "old_name.py": None, "new/name.py": body + "an edit\n", "swap": None, "swap/y.py": "y = 1\n",
           "dir/x.py": None, "dir": "now a file\n", "gone.py": None, "added.py": "added = 1\n",
           "same/empty1.py": None, "same/empty3.py": ""}
    gl.commit(p, c2)
    since, log_mark = len(gl.calls), len(world.logs.records)
    await world.sync()

    assert listing_calls(world, since) == [], "git diffed: no tree call went to the API"
    assert len(compares(world, since)) == 1, "one Compare, for the edited rename"
    assert "Full code sync" not in "\n".join(r.getMessage() for r in world.logs.records[log_mark:]), "not a full sync"
    after = await code_ids(world)
    assert after[blob(p, "moved/b.py")] == before[blob(p, "b.py")], "an exact move keeps the record"
    assert after[blob(p, "NOTES.txt")] == before[blob(p, "Notes.txt")], "a case-only rename keeps the record"
    assert after[blob(p, "new/name.py")] != before[blob(p, "old_name.py")], "a Compare that overflows leaves an edited rename a delete and an add"
    assert blob(p, "same/empty3.py") in after and after[blob(p, "same/empty3.py")] != before[blob(p, "same/empty1.py")], "the empty blob is never paired"
    assert blob(p, "same/empty2.py") in after
    assert blob(p, "swap") not in after and blob(p, "swap/y.py") in after and tree(p, "swap") in after
    assert blob(p, "dir") in after and tree(p, "dir") not in after and blob(p, "dir/x.py") not in after
    assert blob(p, "gone.py") not in after and blob(p, "added.py") in after
    assert after[blob(p, "bulk/f0007.py")] == before[blob(p, "bulk/f0007.py")], "an edit keeps the record"
    assert await world.stream(blob(p, "bulk/f0007.py")) == b"v2 = 7\n"
    assert (await world.diff()).clean()

    # A small push: the Compare is whole and names the edited rename.
    gl.commit(p, {"new/name.py": None, "newer/name2.py": body + "an edit\nand another\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [] and len(compares(world, since)) == 1
    final = await code_ids(world)
    assert final[blob(p, "newer/name2.py")] == after[blob(p, "new/name.py")], "an edited rename keeps the record through Compare"
    assert (await world.diff()).clean()


NAMES = {
    "plain.py": "p = 1\n",
    "latin1-\udce9.py": "l = 1\n",  # a file name that is not valid UTF-8
    "caf\udce9/x.py": "f = 1\n",  # a folder name that is not valid UTF-8
    "caf\udce9/y.py": "g = 2\n",
}


async def test_weburl_is_encoded_the_way_gitlab_writes_it(world, org) -> None:
    """The record id keeps the raw path; the link the user opens carries GitLab's percent-encoding."""
    gl, p = world.gl, org["project"]
    gl.commit(p, EDGE)
    await world.sync()
    for path, tail in [("with space/a b.py", "with%20space/a%20b.py"), ("hash/#1.py", "hash/%231.py"), ("pct/100%.py", "pct/100%25.py")]:
        rec = await world.record(blob(p, path))
        assert rec is not None and str(rec.weburl).endswith("/" + tail), (path, rec and rec.weburl)


async def test_edge_names(world, org) -> None:
    """File and folder names that are not valid UTF-8 get the key GitLab's own walk gives them (by id, never by guessing), and a
    switch of paths neither duplicates nor drops them."""
    gl, p = world.gl, org["project"]
    gl.commit(p, NAMES)
    since = len(gl.calls)
    await world.sync()
    assert [c for c in listing_calls(world, since) if "/repository/tree" in c or c.endswith("/files/.gitattributes")] == []
    via_git = await code_ids(world)
    assert len(via_git) >= 5, via_git
    world.connector.repos.git.mode = "api"
    await world.sync(full=True)
    assert await code_ids(world) == via_git, "git and the API walk key every name alike"


async def test_non_utf8_folder(world, org) -> None:
    """A folder whose name is not valid UTF-8 is matched by its tree id; its children keep their records through an edit."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"caf\udce9/x.py": "f = 1\n", "other/z.py": "z = 1\n"})
    await world.sync()
    before = await code_ids(world)
    gl.commit(p, {"caf\udce9/x.py": "f = 2\n", "other/z.py": None})
    await world.sync()
    after = await code_ids(world)
    kept = {k for k in before if k in after}
    assert any("/caf" in k and k.endswith("x.py") for k in kept), "the child of the odd folder kept its record"
    assert all(after[k] == before[k] for k in kept)
    assert not any("z.py" in k for k in after), "the sibling folder's file was deleted"
    # world.diff() is not asserted: its oracle names the folder by its raw bytes, GitLab (and so the record) by its spelling.


@pytest.mark.parametrize("damage", ["no_stamp", "foreign_checkpoint"])
async def test_scheme_gate(world, org, damage: str) -> None:
    """Git lists only a project whose stored ids are proved raw: a missing stamp or a checkpoint the stamp never saw is checked by the exact
    scan, and a clean scan earns the stamp back."""
    from app.connectors.sources.gitlab.code_scheme import (
        read_code_scheme,
        write_code_scheme,
    )

    gl, p = world.gl, org["project"]
    gl.commit(p, EDGE)
    await world.sync()
    sync_point = world.connector.record_sync_point
    if damage == "no_stamp":
        await write_code_scheme(sync_point, p.id, stampV=0)
    else:
        await world.connector.repos._update_code_repo_checkpoint(p.id, (await world.checkpoint(f"{p.id}-code-repository"))["last_commit_sha"],
                                                                 p.path_with_namespace, p.default_branch, stamp=False)
    gl.commit(p, {"added.py": "a = 1\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [], "the scan found nothing encoded, so git listed"
    assert (await read_code_scheme(sync_point, p.id)).get("stampV") == 2, "a clean scan earned the stamp back"
    assert blob(p, "added.py") in await code_ids(world)
    assert (await world.diff()).clean()


async def test_gitattributes_fail_closed(world, org) -> None:
    """The root .gitattributes comes from git through one capped fetch (no API read); one too big to read defers the project's code step."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {".gitattributes": "*.gen.py linguist-generated\n", "a.py": "a = 1\n", "b.gen.py": "b = 1\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [], "no files/.gitattributes read"
    ids = await code_ids(world)
    assert blob(p, "a.py") in ids and blob(p, "b.gen.py") not in ids, "the rules applied"

    gl.commit(p, {".gitattributes": "# " + "x" * (1_300_000) + "\n", "c.py": "c = 1\n"})
    since = len(gl.calls)
    err = await world.sync(expect_error=True)
    assert "gitattributes" in str(err).lower() or "pending" in str(err).lower()
    assert listing_calls(world, since) == [], "no fallback to an API read"
    assert await code_ids(world) == ids, "nothing deleted, nothing added while the rules cannot be read"


@pytest.mark.behaviour(compare_detects_renames=True)
async def test_move_of_a_record_that_is_not_stored_is_an_add(world, org) -> None:
    """A file moved in GitLab whose old path has no stored record (lost, never written) is stored at the new path as an add, not renamed."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"old/x.py": "x = 1\n", "keep.py": "k = 1\n"})
    await world.sync()
    old = await world.record(blob(p, "old/x.py"))
    assert old is not None
    await world.processor.on_record_deleted(old.id)
    gl.commit(p, {"old/x.py": None, "new/x.py": "x = 1\n"})
    await world.sync()
    ids = await code_ids(world)
    assert blob(p, "new/x.py") in ids and blob(p, "old/x.py") not in ids
    assert (await world.diff()).clean()
