"""File dates from one history walk, against a real git history served by the simulated GitLab's git host.

No graph store is needed: the dates component reads only the git host.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.gitlab.git_dates import GitLabDates
from tests.integration.gitlab_simulated.git_dates_rig import C, DatesRig, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [needs_setpriv]

NON_UTF8 = b"caf\xe9/y.py"  # a raw git path GitLab stores as ``caf/y.py`` (a folder's invalid byte is dropped)


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DatesRig]:
    r, host = await make_rig(tmp_path, monkeypatch)
    try:
        yield r
    finally:
        await host.stop()


def history() -> list[C]:
    """Times are explicit and rise along the history, so the expected dates below are read off it by hand."""
    base = {
        "a.py": b"a1\n", "b.py": b"b1\n", "c.py": b"c1\n", "old/name.py": b"n1\n", "d.py": b"d1\n", "ours.py": b"o1\n",
        "e.py": b"e1\n", "café/x.py": b"x\n", "emoji\U0001f600.py": b"em\n", NON_UTF8: b"y\n",
    }
    commits = [
        C(1, 1000, ops=list(base.items())),
        C(2, 2000, parent=1, ops=[("a.py", b"a2\n")]),
        C(3, 2500, ref="refs/heads/side", parent=1, ops=[("b.py", b"b2\n"), ("side.py", b"s\n")]),
        C(4, 3000, parent=2, ops=[("c.py", b"c2\n"), ("d.py", None)]),
        C(5, 4000, parent=4, merge=[3], ops=[("b.py", b"b2\n"), ("side.py", b"s\n")]),  # a plain merge: it lists nothing
        C(6, 4500, ref="refs/heads/ours", parent=5, ops=[("ours.py", b"o2\n")]),
        C(7, 5000, parent=5, merge=[6]),  # ``-s ours``: the side commit's change is discarded, the commit is still in the history
        C(8, 5500, ref="refs/heads/evil", parent=7, ops=[("e.py", b"e2\n")]),
        C(9, 6000, parent=7, merge=[8], ops=[("e.py", b"e3 (the merge's own resolution)\n")]),  # an evil merge
        C(10, 7000, parent=9, ops=[("old/name.py", None), ("new/name.py", b"n1\n")]),  # a rename: a file starts again at its new name
        C(11, 7500, parent=10, ops=[("d.py", b"d2\n")]),  # d.py is added again after its delete
    ]
    # clock skew: the child's committer time is earlier than its parent's, so git's order and min/max of the times disagree
    commits += [C(20, 8000, parent=11, ops=[("skew.py", b"s1\n")]), C(21, 7900, parent=20, ops=[("skew.py", b"s2\n")])]
    commits += [C(30 + i, 10_000 + i, parent=30 + i - 1 if i else 21, ops=[("many.py", f"m{i}\n".encode())]) for i in range(150)]
    return commits


MS = 1000
EXPECTED = {
    "a.py": (1000, 2000),
    "b.py": (1000, 2500),  # a side commit changed it; the merge that brought it in lists nothing
    "c.py": (1000, 3000),
    "side.py": (2500, 2500),
    "ours.py": (1000, 4500),  # a commit whose change an `-s ours` merge discarded still counts, as the API counts it
    "e.py": (1000, 5500),  # an evil merge's own change is not counted
    "new/name.py": (7000, 7000),  # a renamed file starts again at its new name
    "d.py": (1000, 7500),  # created before its delete, changed by its re-add
    "skew.py": (8000, 7900),  # the newest commit in git's order is the child with the earlier clock: not min/max of the times
    "many.py": (10_000, 10_149),  # 150 commits: its true first commit, not the 100th newest
    "café/x.py": (1000, 1000),
    "emoji\U0001f600.py": (1000, 1000),
}


async def walk(rig: DatesRig, paths: list[str], *, to_stored=None, size_bytes: int | None = None):  # noqa: ANN201
    head = rig.put(history())
    dates = rig.dates()
    try:
        return await dates.dates_for(
            rig.project.id, rig.project.path_with_namespace, head, paths, size_bytes=size_bytes, to_stored=to_stored,
        )
    finally:
        await dates.close()


async def test_walk_dates(rig: DatesRig) -> None:
    """Last-modified and created from the walk equal the dates read off the history by hand: a merge that changes a file, an
    `-s ours` merge, an evil merge, a rename, a re-add, an emoji name, a non-UTF-8 name (through the id-map seam)."""
    paths = [*EXPECTED, "caf/y.py"]
    out = await walk(rig, paths, to_stored={NON_UTF8: "caf/y.py"}.get)

    assert out.action == "git", out
    assert out.dates == {**{p: (c * MS, u * MS) for p, (c, u) in EXPECTED.items()}, "caf/y.py": (1000 * MS, 1000 * MS)}


async def test_git_never_reaches_an_address_the_connector_may_not(rig: DatesRig) -> None:
    """The same live host named as loopback: the REST client refuses that address, so git does too. The per-file path dates the files
    and no request reaches the host. The tests above reach it only under a name that resolves nowhere, through the checked address
    git was pinned to."""
    head = rig.put(history())
    rig._base_override = f"https://localhost:{rig.host.port}"
    dates = rig.dates()
    served = rig.host._served
    try:
        out = await dates.dates_for(rig.project.id, rig.project.path_with_namespace, head, list(EXPECTED))
    finally:
        await dates.close()

    assert (out.action, out.reason) == ("api", "address_refused")
    assert rig.host._served == served


async def test_a_non_utf8_name_without_the_id_map_is_left_undated(rig: DatesRig) -> None:
    """Without the listing's map a raw name matches no stored path (it is not guessed); the other files are dated."""
    out = await walk(rig, [*EXPECTED, "caf/y.py"])

    assert "caf/y.py" not in out.dates
    assert out.dates["a.py"] == (1000 * MS, 2000 * MS)


async def test_created_rules(rig: DatesRig) -> None:
    """Created is the first commit at the current path: a rename starts again at the rename date, a file with 150 commits has
    its true first commit (today's rule takes the 100th newest, 10_049 here)."""
    out = await walk(rig, ["new/name.py", "many.py", "d.py"])

    assert out.dates["new/name.py"][0] == 7000 * MS
    assert out.dates["many.py"] == (10_000 * MS, 10_149 * MS)
    assert out.dates["many.py"][0] != 10_049 * MS
    assert out.dates["d.py"][0] == 1000 * MS


async def test_a_new_head_fetches_only_the_new_commits(rig: DatesRig) -> None:
    head = rig.put(history())
    dates = rig.dates()
    path = rig.project.path_with_namespace
    try:
        first = await dates.dates_for(rig.project.id, path, head, ["a.py"])
        assert first.dates["a.py"] == (1000 * MS, 2000 * MS)

        newer = rig.put([C(900, 20_000, parent=head, ops=[("a.py", b"a3\n")])])
        second = await dates.dates_for(rig.project.id, path, newer, ["a.py"])

        assert second.dates["a.py"] == (1000 * MS, 20_000 * MS)
        asked = [b for b in rig.host.bodies if b"want " in b]
        assert len(asked) == 2 and f"have {head}".encode() in asked[-1], "the second fetch names what the history already holds"
    finally:
        await dates.close()


async def test_a_first_fetch_with_no_size_is_admitted_and_its_size_kept(rig: DatesRig) -> None:
    """No ``repository_size``: the history is fetched anyway (priced inside the budget), and the size it measured prices the next."""
    head = rig.put(history())
    dates = rig.dates()
    path = rig.project.path_with_namespace
    key = dates.git.key_of(rig.project.id)
    try:
        out = await dates.dates_for(rig.project.id, path, head, ["a.py"], size_bytes=None)
        assert out.action == "git" and out.dates["a.py"] == (1000 * MS, 2000 * MS)
        assert key in dates.history.capped and dates.history._learned_kb[key] > 0

        newer = rig.put([C(901, 30_000, parent=head, ops=[("a.py", b"a4\n")])])
        again = await dates.dates_for(rig.project.id, path, newer, ["a.py"], size_bytes=None)
        assert again.dates["a.py"][1] == 30_000 * MS and key not in dates.history.capped, "the kept size is used"
    finally:
        await dates.close()


def test_the_dates_object_is_cheap_to_make(rig: DatesRig) -> None:
    """Building it opens nothing: the git machinery is made on the first walk."""
    d = rig.dates()
    assert isinstance(d, GitLabDates) and d._git is None


async def test_an_already_walked_head_is_not_walked_again_and_never_goes_to_the_api(rig: DatesRig) -> None:
    """Once a head's dates are written, a file the walk cannot date stays undated at no cost: the answer is git's, empty."""
    head = rig.put(history())
    dates = rig.dates()
    path = rig.project.path_with_namespace
    try:
        first = await dates.dates_for(rig.project.id, path, head, ["a.py", "never-listed.py"])
        assert first.action == "git" and "never-listed.py" not in first.dates
        dates.mark_walked(rig.project.id, path, head)
        again = await dates.dates_for(rig.project.id, path, head, ["a.py", "never-listed.py"])
        assert (again.action, again.reason, again.dates) == ("git", "already_walked", {})
    finally:
        await dates.close()


async def test_the_kept_history_is_repacked_after_many_fetches(rig: DatesRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.gitlab import git_dates

    monkeypatch.setattr(git_dates, "REPACK_AFTER_PACKS", 3)
    head = rig.put(history())
    dates = rig.dates()
    path = rig.project.path_with_namespace
    packs = lambda: len(list((next(rig.tmp.rglob("history.git")) / "objects" / "pack").glob("*.pack")))  # noqa: E731
    try:
        await dates.dates_for(rig.project.id, path, head, ["a.py"])
        for i in range(8):
            head = rig.put([C(950 + i, 40_000 + i, parent=head, ops=[("a.py", f"a{i}\n".encode())])])
            out = await dates.dates_for(rig.project.id, path, head, ["a.py"])
            assert out.dates["a.py"] == (1000 * MS, (40_000 + i) * MS)
        assert packs() <= 4, "the packs of the kept history are put into one once there are more than the limit"
        # the repack leaves an empty pack without a promisor marker next to the marked ones; nothing in the history is lost or
        # refused: every commit and tree is there (blobs are absent by design and the history has no remote to fetch them from)
        import subprocess

        hist = next(rig.tmp.rglob("history.git"))
        ok = subprocess.run(
            ["git", "--git-dir", str(hist), "rev-list", "--objects", "--filter=blob:none", "--missing=error", "refs/pipeshub/synced"],
            capture_output=True, check=False,
        )
        assert ok.returncode == 0, ok.stderr.decode()
        assert not subprocess.run(["git", "--git-dir", str(hist), "config", "--get-regexp", "^remote\\."], capture_output=True, check=False).stdout
    finally:
        await dates.close()


async def test_the_history_logs_under_a_gitlab_name(rig: DatesRig, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    caplog.set_level(logging.INFO)
    out = await walk(rig, ["a.py"])
    assert out.action == "git"
    names = {r.getMessage() for r in caplog.records}
    assert "gitlab.commit_history.fetched" in names and "gitlab.commit_history.walked" in names
    assert not [n for n in names if n.startswith("github.commit_history")]
