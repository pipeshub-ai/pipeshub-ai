"""The connector's git mode on the stack: code is read from a git smart-HTTP host that serves the simulator's repositories
(stack version).

``@pytest.mark.git_mode`` makes the harness mirror every simulator commit into a real bare repository (``sim/gitmirror.py``,
the commit ids the REST API answers are the real ones) and points the connector's ``GitSync`` at a loopback TLS host serving them
(``tests/support/git_host.GitHttpHost``). Everything else is as in the other modules: Neo4j and ArangoDB, the simulated GitHub
for REST and GraphQL, and PipesHub compared with GitHub after every sync (``world.diff()``).

What the git host proves is the client side only (what the connector asks for and does with the answers); GitHub's own limits are
the earlier measurements'.
"""

import shutil

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.git_mode, pytest.mark.timeout(300)]

REST_CODE_READS = ("/git/trees/", "/git/blobs/", "/contents/")


def code_files(n: int, prefix: str = "src/m") -> dict[str, str]:
    return {f"{prefix}{i}.py": f"print({i})\n" * (1 + i % 4) for i in range(n)}


def rest_code_reads(world, since: int = 0) -> list[str]:
    """REST reads of code: trees, blobs and file contents. The root ``.gitattributes`` is read through the contents API by
    design (its linguist rules, not a file's content), so it is left out."""
    return [c.path for c in world.gh.calls[since:]
            if any(m in c.path for m in REST_CODE_READS) and not c.path.endswith("/contents/.gitattributes")]


def upload_packs(world) -> list[bytes]:
    return [b for b in world.git_host.bodies if b"want " in b]


async def test_a_full_sync_reads_code_from_git_and_matches_github(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    files = code_files(40)
    files |= {"docs/with space.md": "spaces\n", "deep/a/b/c/d.txt": "deep\n", "naïve/ü.py": "unicode\n"}
    gh.commit(repo, files)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    assert upload_packs(world), "git mode never fetched"
    assert any(b"filter blob:none" in b for b in upload_packs(world)), "no tree-only listing fetch"
    assert not rest_code_reads(world), f"code was read through the REST API: {rest_code_reads(world)[:5]}"
    for path in ("src/m3.py", "docs/with space.md", "naïve/ü.py"):
        assert await world.stream_text(f"/{repo.id}/blob/{path}") == files[path]
    assert any(a and a.startswith("Basic ") for a in world.git_host.authorizations)


async def test_an_incremental_sync_takes_the_delta_from_git(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    gh.commit(repo, code_files(30))
    await world.sync()
    mark = len(gh.calls)
    gh.commit(repo, {"src/m1.py": "changed\n", "src/m2.py": None, "src/new.py": "new\n"})
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    assert not [c for c in gh.calls[mark:] if "/compare/" in c.path], "the delta was read through the Compare API"
    assert not rest_code_reads(world)
    assert await world.stream_text(f"/{repo.id}/blob/src/m1.py") == "changed\n"


@pytest.mark.behaviour(tree_truncate_over=20)
async def test_a_tree_the_rest_api_truncates_is_listed_completely_through_git(world, org) -> None:
    """the Trees API gives up at 20 entries here (100,000 on GitHub); git lists the whole tree."""
    gh, repo = world.gh, org["repo"]
    files = code_files(60)
    gh.commit(repo, files)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    stored = set(await world.by_type("CODE_FILE"))
    assert {f"/{repo.id}/blob/{p}" for p in files} <= stored, "a file of the truncated tree is missing"


@pytest.mark.behaviour(tree_truncate_over=20)
async def test_with_git_down_a_truncated_walk_prunes_nothing(world, org) -> None:
    """when git cannot list, the REST walk runs; it is incomplete (truncated), so a record it did not see stays."""
    gh, repo = world.gh, org["repo"]
    gh.commit(repo, code_files(60))
    await world.sync()
    before = await world.live_docs()
    world.git_host.faults["/acme/"] = (500, b"down")
    gh.commit(repo, {"src/m0.py": "changed\n"})
    await world.sync()
    after = await world.live_docs()
    lost = {k for k in before if k not in after and "/blob/" in k}
    assert not lost, f"a truncated REST walk pruned {sorted(lost)[:5]}"
    assert world.git_host.paths, "the control: git was asked and refused"


async def test_three_repositories_sync_through_git_and_match_github(world, org) -> None:
    gh = world.gh
    repos = [org["repo"]]
    for n in range(2):
        extra = gh.add_repo(org["org"], f"extra{n}", files=code_files(25, prefix=f"e{n}/f"))
        org["core"].repo_roles[extra.id] = "write"
        repos.append(extra)
    gh.commit(org["repo"], code_files(25))
    world.configure(repos)
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    assert not rest_code_reads(world)
    served = {p.split("/")[1] for p in world.git_host.paths if p.endswith("git-upload-pack")}
    assert served >= {"acme"}
    for r in repos:
        assert any(f"/acme/{r.name}.git" in p for p in world.git_host.paths), f"{r.name} was never fetched from git"


async def test_a_renamed_repository_is_fetched_again_under_its_new_name(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    gh.commit(repo, code_files(10))
    await world.sync()
    new_name = "widgets-renamed"
    old_name = repo.name
    # GitHub renames the repository (its API answers with the new name, the old name redirects) and its git host moves with it
    srv = world.git_root / "srv" / "acme"
    shutil.move(str(srv / f"{old_name}.git"), str(srv / f"{new_name}.git"))
    gh.rename_repo(repo, new_name)
    world.git_host.redirects[f"/acme/{old_name}.git"] = f"https://localhost:{world.git_host.port}/acme/{new_name}.git/info/refs?service=git-upload-pack"
    gh.commit(repo, {"src/after.py": "after rename\n"})
    mark = len(gh.calls)
    await world.sync()
    assert any(f"/acme/{new_name}.git" in p for p in world.git_host.paths), "the retry under the new name never happened"
    assert not rest_code_reads(world, mark)


async def test_files_read_one_by_one_have_a_size_and_a_full_sync_fills_in_a_missing_one(world, org) -> None:
    """Left to itself (``auto``) the connector reads a few files one REST call each when they are indexed. No fetch measures them, so
    the Trees API does. A file stored without its size gets it from the next full sync and is not indexed again."""
    gh, repo = world.gh, org["repo"]
    files = code_files(6)
    gh.commit(repo, files)
    connector = await world.start()
    connector.repos.git.mode = "auto"
    await world.sync()
    assert connector.repos.git.stats.source == "api", "the scenario did not happen: the content came from git"
    sizes = {f"/{repo.id}/blob/{path}": len(text.encode()) for path, text in files.items()}
    stored = await world.by_type("CODE_FILE")
    assert {ext: stored[ext].get("sizeInBytes") for ext in sizes} == sizes

    lost = min(sizes)
    await world.graph.update_node(stored[lost]["id"], "records", {"sizeInBytes": None})
    assert (await world.by_type("CODE_FILE"))[lost].get("sizeInBytes") is None
    sent = len(world.producer.history)
    await world.sync(full=True)
    after = (await world.by_type("CODE_FILE"))[lost]
    assert (after.get("sizeInBytes"), after["indexingStatus"]) == (sizes[lost], "COMPLETED")
    asked = [m["eventType"] for _, m in world.producer.history[sent:]
             if (m.get("payload") or {}).get("recordId") == stored[lost]["id"] and m.get("eventType") in ("newRecord", "updateRecord", "reindexRecord")]
    assert not asked, "a file whose content did not change was indexed again"
    diff = await world.diff()
    assert diff.clean(), diff


async def test_full_sync_keeps_unchanged(world, org) -> None:
    """A platform full sync with nothing changed in the repository still leaves every code record visible to a reader: the
    unlink after a full sync removes what the sync did not write, so a record git skips as unchanged must be noted kept."""
    gh, repo = world.gh, org["repo"]
    gh.commit(repo, code_files(30))
    await world.sync()
    before = {k for k in await world.live_docs() if "/blob/" in k}
    assert len(before) >= 30
    await world.sync(full=True)
    after = {k for k in await world.live_docs() if "/blob/" in k}
    assert not before - after, f"a full sync with no change lost {sorted(before - after)[:5]}"
    diff = await world.diff()
    assert diff.clean(), diff
    assert world.git_host.bodies, "the control: git mode ran"
