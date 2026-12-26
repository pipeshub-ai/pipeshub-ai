"""Listing with git: key parity, switching between the paths, the scheme gate, fallbacks and the odd shapes of a repository (glsim, a real git host, a real graph store)."""

from __future__ import annotations

import shutil
import unicodedata
from collections import Counter
from pathlib import Path

import pytest

from app.connectors.sources.gitlab import git_sync
from app.connectors.sources.gitlab import repos as repos_mod
from app.connectors.sources.gitlab.code_scheme import read_code_scheme
from app.connectors.sources.gitlab.repos import (
    EXCLUDE_MEANING_VERSION,
    ReposSync,
    _code_sync_point_key,
)
from tests.integration.gitlab_simulated.glsim import git_host as glsim_git_host
from tests.integration.gitlab_simulated.test_gitlab_sim_git_listing import (
    blob,
    code_ids,
    listing_calls,
    tree,
)

pytestmark = pytest.mark.git


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(git_sync, "_sleep", instant)


def gql_pages(world, since: int) -> int:
    return sum(1 for c in world.api_calls(since=since) if c.operation == "tree")


async def code_docs(world) -> list[dict]:
    return [d for d in await world.record_docs() if "/-/" in str(d.get("externalRecordId") or "") and not d.get("isDeleted")]


async def dupes(world, p) -> dict[str, int]:
    """Duplicates: two live records with one external id, or a record whose id path is not in GitLab's tree but decodes to one
    that is (an encoded leftover next to the raw record)."""
    from urllib.parse import unquote

    ids = [str(d["externalRecordId"]) for d in await code_docs(world)]
    tree_paths = set(world.code_tree(p))
    real = tree_paths | {"/".join(t.split("/")[:k]) for t in tree_paths for k in range(1, t.count("/") + 1)}

    def path_of(i: str) -> str:
        return i.split("/-/", 1)[1].split("/", 2)[2]

    out = {i: n for i, n in Counter(ids).items() if n > 1}
    out.update({i: 2 for i in ids if path_of(i) not in real and unquote(path_of(i)) in real})
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Key parity over hostile names, and switching paths git -> API -> git across incrementals and platform full syncs
# ---------------------------------------------------------------------------------------------------------------------
RICH = {
    "a b.py": "ab = 1\n",
    "a%20b.py": "literal_pct20 = 1\n",
    "x y.py": "same = 1\n",
    "x%20y.py": "same = 1\n",  # same blob as "x y.py": the API path's movedFrom of "x y.py" is this file's raw id
    "café.py": "nfc = 1\n",
    "café.py": "nfd = 1\n",
    "emoji/\U0001f680 rocket.py": "r = 1\n",
    "q/what?.py": "q = 1\n",
    "q/plus+amp&eq=.py": "p = 1\n",
    "hash/#x.py": "h = 1\n",
    "pct/%41.py": "pa = 1\n",
    "pct/%E9.py": "pe = 1\n",
    "pct/%.py": "pp = 1\n",
    "pct/%2F.txt": "lit\n",
    "dossier é/fichier ü.py": "d = 1\n",
    "日本/語.py": "j = 1\n",
    "lfs/big.bin": "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 12345\n",
    "empty/blank.txt": "",
    "semi;colon'quote.py": "s = 1\n",
    "brackets/[x](y){z}.py": "b = 1\n",
}


async def test_parity_and_switching_rich_names(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, RICH)
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [], "first sync listed through git"
    ids_git = await code_ids(world)
    assert (await world.diff()).clean(), await world.diff()
    assert not await dupes(world, p)

    git = world.connector.repos.git
    git.mode = "api"
    since = len(gl.calls)
    await world.sync(full=True)
    assert gql_pages(world, since) > 0
    ids_api = await code_ids(world)
    assert set(ids_api) == set(ids_git), (sorted(set(ids_api) ^ set(ids_git)))
    changed = {k for k in ids_git if ids_api.get(k) != ids_git[k]}
    assert not changed, f"records re-created or swapped when the API path listed: {sorted(changed)}"

    git.mode = "auto"
    gl.commit(p, {"a b.py": "ab = 2\n", "new file.py": "n = 1\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    ids_inc = await code_ids(world)
    assert all(ids_inc[k] == v for k, v in ids_git.items())

    since = len(gl.calls)
    await world.sync(full=True)
    assert listing_calls(world, since) == [] and gql_pages(world, since) == 0, "platform full sync listed through git"
    assert await code_ids(world) == ids_inc

    git.mode = "api"
    gl.commit(p, {"x y.py": "same = 2\n", "api only.py": "a = 1\n"})
    await world.sync()
    git.mode = "auto"
    gl.commit(p, {"after api.py": "z = 1\n", "a%20b.py": None})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    final = await code_ids(world)
    assert all(final[k] == v for k, v in ids_inc.items() if k != blob(p, "a%20b.py"))
    assert blob(p, "a%20b.py") not in final and blob(p, "a b.py") in final
    assert not await dupes(world, p)
    assert (await world.diff()).clean(), await world.diff()


async def test_two_names_with_one_look_are_both_removed_by_one_commit(world, org) -> None:
    """Two files whose names differ only in how the accent is stored are two files: a commit that deletes both, among others, leaves
    neither, in the next sync and with no full listing."""
    gl, p = world.gl, org["project"]
    pair = [unicodedata.normalize(form, "caf\u00e9.py") for form in ("NFD", "NFC")]
    assert pair[0] != pair[1]
    files = {name: f"v = {i}\n" for i, name in enumerate([*pair, *(f"m{n}.py" for n in range(10))])}
    gl.commit(p, {**files, "keep.py": "k = 1\n"})
    await world.sync()
    before = await code_ids(world)
    assert {blob(p, name) for name in files} <= set(before)

    gl.commit(p, dict.fromkeys(files))
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    left = [str(d["externalRecordId"]) for d in await code_docs(world)]
    assert not {blob(p, name) for name in files} & set(left), left
    assert left.count(blob(p, "keep.py")) == 1
    assert (await world.diff()).clean(), await world.diff()


# ---------------------------------------------------------------------------------------------------------------------
# A name GitLab's listing cannot be read must not stop every other stale record of the project from being pruned
# ---------------------------------------------------------------------------------------------------------------------
async def test_unresolved_name_keeps_only_its_records(world, org, monkeypatch) -> None:
    """A name GitLab's listing cannot be read for keeps its own stored records (and their folders); a file deleted in GitLab is still
    pruned in the same full listing, and the checkpoint stays so the next run looks again."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"caf\udce9/x.py": "f = 1\n", "plain/gone.py": "g = 1\n", "keep.py": "k = 1\n"})
    await world.sync()
    first = await code_ids(world)
    odd = [k for k in first if "/-/blob/HEAD/caf" in k]
    assert len(odd) == 1 and blob(p, "plain/gone.py") in first

    async def unreadable(*_a, **_k) -> None:
        return None

    monkeypatch.setattr(world.connector.repos, "_gitlab_folder_listing", unreadable)
    gl.commit(p, {"plain/gone.py": None, "added.py": "a = 1\n"})
    await world.sync(full=True)
    after = await code_ids(world)
    assert blob(p, "plain/gone.py") not in after, "a file deleted in GitLab is pruned although another name is unresolved"
    assert after[odd[0]] == first[odd[0]], "the unresolved name keeps its record"
    assert blob(p, "added.py") in after
    assert not (await world.checkpoint(f"{p.id}-code-repository")).get("last_commit_sha"), "no checkpoint was written"


async def test_twin_spelled_alike_is_a_collision(world, org) -> None:
    """A non-UTF-8 name that GitLab spells like its UTF-8 twin (equal blobs): the UTF-8 path keeps the key, and a file deleted in GitLab
    is still pruned by the same full listing."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"latin1-\udce9.py": "twin = 1\n", "latin1-\u00e9.py": "twin = 1\n", "plain/gone.py": "g = 1\n"})
    await world.sync()
    assert blob(p, "latin1-\u00e9.py") in await code_ids(world)
    gl.commit(p, {"plain/gone.py": None})
    await world.sync(full=True)
    after = await code_ids(world)
    assert blob(p, "plain/gone.py") not in after and blob(p, "latin1-\u00e9.py") in after
    assert (await world.checkpoint(f"{p.id}-code-repository")).get("last_commit_sha"), "a collision is settled, not unresolved: the checkpoint advances"


@pytest.mark.behaviour(graphql_folder_entry_latin1=True)
async def test_folder_entry_and_children_spelled_differently(world, org) -> None:
    """GitLab spells an odd folder's own entry one way and the folder part of its children's paths another. The children are matched by id,
    the walk's keys are all stored, and the run ends with a checkpoint."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"wn\udce9/s\udce8/h.py": "h = 1\n", "wn\udce9/k.py": "k = 1\n", "keep.py": "k = 1\n"})
    await world.sync()
    via_git = set(await code_ids(world))
    assert blob(p, "wn/s/h.py") in via_git and blob(p, "wn/k.py") in via_git and tree(p, "wn/s") in via_git
    assert (await world.checkpoint(f"{p.id}-code-repository")).get("last_commit_sha"), "nothing was left unresolved"
    # GitLab's own walk cannot write ``wn/s`` here (its parent ``wn`` is not an entry GitLab lists), so it ends incomplete; every key it
    # does store is one git stored.
    world.connector.repos.git.mode = "api"
    await world.sync(full=True, expect_error=True)
    assert set(await code_ids(world)) <= via_git


async def test_nested_non_utf8_first_sync_parity(world, org) -> None:
    """The API walk stores a record for a file under a non-UTF-8 folder inside another; the git listing must store the same."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"bad\udce9/sub\udce8/n.py": "n = 1\n", "keep.py": "k = 1\n"})
    await world.sync()
    via_git = set(await code_ids(world))
    world.connector.repos.git.mode = "api"
    await world.sync(full=True)
    via_api = set(await code_ids(world))
    assert via_git == via_api, sorted(via_git ^ via_api)


# ---------------------------------------------------------------------------------------------------------------------
# The scheme gate: rollback to an older build (no nonce; encoded ids), platform full sync with the head unchanged, roll forward
# ---------------------------------------------------------------------------------------------------------------------
def _old_build(monkeypatch, *, encoded: bool) -> None:
    async def old_checkpoint(self, project_id, commit_sha, project_path, branch, *, stamp=False) -> None:
        data = {"last_commit_sha": commit_sha, "project_path": project_path, "branch": branch,
                "exclude_meaning": EXCLUDE_MEANING_VERSION}
        await self.c.record_sync_point.update_sync_point(_code_sync_point_key(project_id), data)
        await self._record_synced_commit(project_id, commit_sha)

    monkeypatch.setattr(ReposSync, "_update_code_repo_checkpoint", old_checkpoint)
    if encoded:
        def old_rekey(self, node, project_path, walk_ref, kind) -> dict:
            web = str(node.get("webPath") or "")
            return {**node, "webPath": web.replace(f"/-/{kind}/{walk_ref}/", f"/-/{kind}/HEAD/", 1), "movedFrom": None}

        monkeypatch.setattr(ReposSync, "_rekey_entry", old_rekey)


ROLL = {"a b/x.py": "x = 1\n", "plain.py": "p = 1\n", "pct/%2F.txt": "lit\n", "café/y.py": "y = 1\n"}


@pytest.mark.parametrize("variant", ["unchanged_run_first", "edit_first", "sha_only_control"])
async def test_rollback_full_sync_roll_forward(world, org, variant: str) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, ROLL)
    await world.sync()  # new build, git
    before = await code_ids(world)
    assert blob(p, "a b/x.py") in before

    with pytest.MonkeyPatch.context() as mp:  # roll back: an encoded-id build runs a platform full sync, head unchanged
        _old_build(mp, encoded=True)
        world.connector.repos.git.mode = "api"
        await world.sync(full=True)
        rolled = await code_ids(world)
        assert any("%20" in k for k in rolled), "the old build stored encoded ids"

    if variant == "sha_only_control":
        def sha_only(checkpoint, scheme) -> bool:
            return scheme.get("stampV") == 2 and (not (checkpoint or {}).get("last_commit_sha")
                                                  or (checkpoint or {}).get("last_commit_sha") == scheme.get("stampSha"))
        world_mp = pytest.MonkeyPatch()
        world_mp.setattr(repos_mod, "stamp_valid", sha_only)
    await world.restart()  # roll forward: the new build again
    world.connector.repos.git.mode = "auto"
    pages = 0
    if variant == "unchanged_run_first":
        since = len(gl.calls)
        await world.sync()
        pages += gql_pages(world, since)
    gl.commit(p, {"a b/x.py": "x = 2\n"})
    since = len(gl.calls)
    await world.sync()
    pages += gql_pages(world, since)
    if variant == "sha_only_control":
        world_mp.undo()
    d = await dupes(world, p)
    ids = await code_ids(world)
    if variant == "sha_only_control":
        assert d, "control: the sha-only stamp must leave a duplicate (the probe would not see the defect otherwise)"
        return
    assert not d, f"duplicate code records after rollback and roll forward: {d}"
    assert not any("%20" in k or "%25" in k for k in ids), [k for k in ids if "%" in k]
    assert pages >= 1, "the encoded store was walked through GraphQL once"
    gl.commit(p, {"plain.py": "p = 2\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == [], "then git"
    since = len(gl.calls)
    await world.sync(full=True)
    assert gql_pages(world, since) == 0 and listing_calls(world, since) == [], "migrated + platform full sync -> git, 0 GraphQL pages"
    assert not await dupes(world, p)
    assert (await world.diff()).clean(), await world.diff()


async def test_encoded_store_from_older_build_first(world, org) -> None:
    """A store written only by an older build (encoded ids, literal % file), then this build after a push: GraphQL once, then git."""
    gl, p = world.gl, org["project"]
    gl.commit(p, ROLL)
    with pytest.MonkeyPatch.context() as mp:
        _old_build(mp, encoded=True)
        mp.setenv("GITLAB_GIT_MODE", "api")
        await world.restart()
        await world.sync()
        assert any("%2520" not in k and "%20" in k for k in await code_ids(world))
        assert blob(p, "pct/%252F.txt") in await code_ids(world)
    await world.restart()
    gl.commit(p, {"plain.py": "p = 2\n"})
    since = len(gl.calls)
    await world.sync()
    assert gql_pages(world, since) >= 1
    gl.commit(p, {"plain.py": "p = 3\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    since = len(gl.calls)
    await world.sync(full=True)
    assert gql_pages(world, since) == 0
    ids = await code_ids(world)
    assert blob(p, "pct/%2F.txt") in ids and not any("%20" in k or "%25" in k for k in ids)
    assert not await dupes(world, p)
    assert (await world.diff()).clean(), await world.diff()


# ---------------------------------------------------------------------------------------------------------------------
# Refusals and limits that stop git for a project
# ---------------------------------------------------------------------------------------------------------------------
FILES = {"a.py": "a = 1\n", "src/b.py": "b = 2\n"}


async def test_transient_three_runs_is_lasting(world, org, monkeypatch) -> None:
    monkeypatch.setitem(glsim_git_host.RECORDED, "server_error", (500, b"Internal Server Error", "fatal: unable to access"))
    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    await world.sync()
    ids = await code_ids(world)
    world.git_host.fault = "server_error"
    outcomes = []
    for i in range(3):
        gl.commit(p, {f"t{i}.py": f"t = {i}\n"})
        since = len(gl.calls)
        err = await world.sync(expect_error=(i < 2)) if i < 2 else await world.sync()
        outcomes.append((bool(listing_calls(world, since)), bool(err)))
        now = await code_ids(world)
        assert all(now.get(k) == v for k, v in ids.items()), "no record lost"
    assert outcomes == [(False, True), (False, True), (True, False)], outcomes
    final = await code_ids(world)
    assert all(blob(p, f"t{i}.py") in final for i in range(3))
    st = await read_code_scheme(world.connector.record_sync_point, p.id)
    assert st.get("gitOffSkips") == 1


async def test_disk_budget_refusal_takes_api(world, org, monkeypatch) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    await world.sync()

    def refuse(self) -> None:
        raise git_sync.ListingError(git_sync.git_cli.GitFailure("disk", "budget"))

    monkeypatch.setattr(git_sync.GitLabGit, "_fsize", refuse)
    gl.commit(p, {"c.py": "c = 3\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since), "the API path listed"
    assert blob(p, "c.py") in await code_ids(world)
    st = await read_code_scheme(world.connector.record_sync_point, p.id)
    assert st.get("gitOffFails") == 1 and st.get("gitOffSkips") == 1
    assert (await world.diff()).clean()


async def test_host_ignores_filter_takes_api(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, FILES)
    bare = gl.git_mirror.bare(p)
    gl.git_mirror._git(bare, "config", "uploadpack.allowFilter", "false")
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since), "a host that sends blobs is not used for listing: the API path listed"
    assert blob(p, "src/b.py") in await code_ids(world)
    st = await read_code_scheme(world.connector.record_sync_point, p.id)
    assert st.get("gitOffFails") == 1
    assert (await world.diff()).clean()


async def test_unreadable_gitattributes_three_runs_is_lasting(world, org) -> None:
    """An unreadable .gitattributes counts as a transient failure: the third run in a row takes the API path."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {".gitattributes": "# " + "x" * 1_300_000 + "\n", "a.py": "a = 1\n"})
    synced = []
    for i in range(4):
        gl.commit(p, {f"g{i}.py": f"g = {i}\n"})
        since = len(gl.calls)
        err = None
        try:
            err = await world.sync(expect_error=True)
        except AssertionError:
            err = None
        synced.append((bool(listing_calls(world, since)), err is not None, blob(p, f"g{i}.py") in await code_ids(world)))
    assert any(s[0] and s[2] for s in synced), f"the project's code never synced (deferred every run): {synced}"


# ---------------------------------------------------------------------------------------------------------------------
# Incremental edge cases
# ---------------------------------------------------------------------------------------------------------------------
async def test_force_push_exact_delta(world, org) -> None:
    gl, p = world.gl, org["project"]
    c1 = gl.commit(p, {"a.py": "a = 1\n", "b.py": "b = 1\n", "c/c.py": "c = 1\n"})
    await world.sync()
    before = await code_ids(world)
    gl.commit(p, {"d.py": "d = 1\n", "a.py": "a = 2\n"})
    await world.sync()
    assert blob(p, "d.py") in await code_ids(world)
    p.branches[p.default_branch] = c1.sha  # force-push: the branch is rewound and a different commit pushed on it
    gl.git_mirror.point(p, p.default_branch, c1.sha)
    gl.commit(p, {"e.py": "e = 1\n", "c/c.py": None})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    after = await code_ids(world)
    assert blob(p, "d.py") not in after and blob(p, "e.py") in after and blob(p, "c/c.py") not in after
    assert tree(p, "c") not in after
    assert after[blob(p, "a.py")] == before[blob(p, "a.py")] and after[blob(p, "b.py")] == before[blob(p, "b.py")]
    assert await world.stream(blob(p, "a.py")) == b"a = 1\n"
    assert (await world.diff()).clean(), await world.diff()


async def test_cache_lost_full_git_listing(world, org) -> None:
    """The synced commit is not in the listing cache any more (a new container, a swept cache): a full git listing, no API listing,
    deleted files pruned, records kept."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n", "b.py": "b = 1\n", "d/x.py": "x = 1\n"})
    await world.sync()
    before = await code_ids(world)
    shutil.rmtree(Path(world.git_dir) / "cache", ignore_errors=True)
    await world.restart()
    gl.commit(p, {"b.py": None, "d/x.py": None, "n.py": "n = 1\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    after = await code_ids(world)
    assert blob(p, "b.py") not in after and blob(p, "d/x.py") not in after and tree(p, "d") not in after
    assert after[blob(p, "a.py")] == before[blob(p, "a.py")]
    assert (await world.diff()).clean(), await world.diff()


async def test_branch_switch_and_back(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a.py": "a = 1\n", "main_only.py": "m = 1\n"})
    gl.add_branch(p, "feature")
    gl.commit(p, {"feature_only.py": "f = 1\n", "main_only.py": None}, branch="feature")
    await world.sync()
    before = await code_ids(world)
    world.set_branch("feature")
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    mid = await code_ids(world)
    assert blob(p, "feature_only.py") in mid and blob(p, "main_only.py") not in mid
    assert mid[blob(p, "a.py")] == before[blob(p, "a.py")]
    world.set_branch(None)
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    back = await code_ids(world)
    assert blob(p, "feature_only.py") not in back and blob(p, "main_only.py") in back
    assert (await world.diff()).clean(), await world.diff()


async def test_delete_then_readd_between_syncs(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {"x.py": "x = 1\n", "y.py": "y = 1\n"})
    await world.sync()
    before = await code_ids(world)
    gl.commit(p, {"x.py": None})
    gl.commit(p, {"x.py": "x = 1\n"})
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    assert (await code_ids(world)) == before
    gl.commit(p, {"y.py": None})
    await world.sync()
    gl.commit(p, {"y.py": "y = 1\n"})
    await world.sync()
    assert blob(p, "y.py") in await code_ids(world)
    assert not await dupes(world, p)
    assert (await world.diff()).clean(), await world.diff()


async def test_merge_commit_head(world, org) -> None:
    """A merge commit as the new head: diff-tree compares the two trees, so the merged-in files arrive."""
    gl, p = world.gl, org["project"]
    c1 = gl.commit(p, {"a.py": "a = 1\n"})
    await world.sync()
    gl.add_branch(p, "topic", ref=c1.sha)
    side = gl.commit(p, {"side.py": "s = 1\n"}, branch="topic")
    gl.commit(p, {"main2.py": "m = 1\n"})
    head = p.branches[p.default_branch]
    tree_now = dict(p.commits[head].tree) | {"side.py": b"s = 1\n"}
    bare = gl.git_mirror.bare(p)
    # the merge's tree must hold both sides: build it with an index
    import os
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as work:
        env = {**os.environ, "GIT_DIR": str(bare), "GIT_INDEX_FILE": f"{work}/idx", "GIT_AUTHOR_NAME": "s", "GIT_AUTHOR_EMAIL": "s@e.t",
               "GIT_COMMITTER_NAME": "s", "GIT_COMMITTER_EMAIL": "s@e.t"}
        subprocess.run(["git", "read-tree", head], env=env, check=True)
        blob_id = subprocess.run(["git", "hash-object", "-w", "--stdin"], input=b"s = 1\n", env=env, check=True,
                                 capture_output=True).stdout.decode().strip()
        subprocess.run(["git", "update-index", "--add", "--cacheinfo", f"100644,{blob_id},side.py"], env=env, check=True)
        t = subprocess.run(["git", "write-tree"], env=env, check=True, capture_output=True).stdout.decode().strip()
        merged = subprocess.run(["git", "commit-tree", t, "-p", head, "-p", side.sha, "-m", "merge"], env=env, check=True,
                                capture_output=True).stdout.decode().strip()
    from tests.integration.gitlab_simulated.glsim.model import Commit
    p.commits[merged] = Commit(merged, dict(tree_now), [head, side.sha], gl.clock.tick(), "merge")
    p.branches[p.default_branch] = merged
    gl.git_mirror.point(p, p.default_branch, merged)
    since = len(gl.calls)
    await world.sync()
    assert listing_calls(world, since) == []
    ids = await code_ids(world)
    assert blob(p, "side.py") in ids and blob(p, "main2.py") in ids
    assert (await world.diff()).clean(), await world.diff()
