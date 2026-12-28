"""Attacks on the fixes: removal must act only on a definite answer from GitLab, and data
written by the old code must end up consistent."""

import uuid
from collections.abc import Callable

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from tests.integration.gitlab_simulated.glsim.gql import escape_path
from tests.integration.gitlab_simulated.glsim.model import Membership
from tests.integration.gitlab_simulated.helpers import ends, fail, on, pid


async def test_deletion_sweep_failing_halfway_removes_nothing(world, org) -> None:
    """A lookup that fails in the middle of the sweep is not a deletion and not a sync failure: nothing is
    removed, the item is retried, and a later sync removes it."""
    gl, p = world.gl, org["project"]
    issues = [gl.add_issue(p, f"Issue {n:03}", author=org["dev"]) for n in range(130)]
    await world.sync()
    issues[0].deleted = True
    fail(world, ends(f"{pid(p)}/issues/{issues[0].iid}"), status=502, times=100)
    await world.sync()
    assert len(await world.names("TICKET")) == 130
    gl.faults.clear()
    await world.sync_confirmed()
    assert len(await world.names("TICKET")) == 129


async def test_sweep_that_comes_back_empty_removes_only_confirmed_deletions(world, org) -> None:
    gl, p = world.gl, org["project"]
    keep = [gl.add_issue(p, f"Keep {n}", author=org["dev"]) for n in range(3)]
    gone = gl.add_issue(p, "Gone", author=org["dev"])
    await world.sync()
    gone.deleted = True
    # The check's GraphQL batch fails once, so it asks REST by iid, and that answers 200 with nothing: every stored
    # issue becomes a candidate, and only the one GitLab answers 404 for, twice, is removed.
    graphql = fail(world, lambda m, path, q: m == "POST" and path == "/api/graphql", status=500, times=1)
    empty = fail(world, lambda m, path, q: m == "GET" and path.endswith(f"{pid(p)}/issues") and "iids" in q,
                 status="empty", times=1)
    await world.sync_confirmed()
    assert graphql.times == 0 and empty.times == 0
    assert await world.names("TICKET") == sorted(i.title for i in keep)


async def test_candidate_lookup_failing_keeps_the_issue(world, org) -> None:
    gl, p = world.gl, org["project"]
    a = gl.add_issue(p, "A", author=org["dev"])
    b = gl.add_issue(p, "B", author=org["dev"])
    await world.sync()
    b.deleted = True
    fail(world, ends(f"{pid(p)}/issues/{b.iid}"), status=500, times=100)
    await world.sync()                      # a failed lookup is retried, it is not a sync failure
    assert await world.names("TICKET") == ["A", "B"]
    gl.faults.clear()
    await world.sync_confirmed()
    assert await world.names("TICKET") == ["A"]
    assert a


async def test_moved_and_deleted_in_the_same_window(world, org) -> None:
    gl, p = world.gl, org["project"]
    other = gl.add_project(org["group"], "elsewhere")
    moved = gl.add_issue(p, "Moved", author=org["dev"])
    gone = gl.add_issue(p, "Gone", author=org["dev"])
    await world.sync()
    copy = gl.add_issue(other, "Moved", author=org["dev"])
    moved.state, moved.moved_to_id = "closed", copy.id
    gl.touch(moved)
    gone.deleted = True
    await world.sync_confirmed()
    assert await world.names("TICKET") == ["Moved"]


async def test_project_answering_503_or_401_removes_nothing(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    fail(world, lambda m, path, q: path.endswith("/api/v4/projects/acme%2Fwidgets"), status=503, times=100)
    await world.sync(expect_error=True)
    gl.faults.clear()
    gl.sync_token.revoked = True
    await world.sync(expect_error=True)
    gl.sync_token.revoked = False
    diff = await world.diff()
    assert diff.clean(), diff


async def test_empty_or_failed_repository_walk_removes_no_file(world, org) -> None:
    gl, p = world.gl, org["project"]
    await world.sync()
    # Force a full walk (an admin full sync), with the tree failing on its second page.
    gl.commit(p, {f"lib/m{n:03}.py": "x\n" for n in range(150)})
    await world.sync()
    fail(world, on("/api/graphql", method="POST"), status=502, times=100, skip=1)
    await world.sync(full=True, expect_error=True)
    gl.faults.clear()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_member_listing_answering_empty_keeps_stored_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    fail(world, ends(f"{pid(p)}/members/all"), status="empty", times=100)
    # Who may read the project is unknown: its stored access is kept unchecked, and the run says so.
    err = await world.sync(expect_error=True)
    assert "GitLab listed none" in str(err)
    gl.faults.clear()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_many_issues_changed_in_the_same_millisecond(world, org) -> None:
    gl, p = world.gl, org["project"]
    issues = [gl.add_issue(p, f"Issue {n:03}", author=org["dev"]) for n in range(250)]
    stamp = gl.clock.tick()
    for i in issues:
        i.updated_at = stamp
    await world.sync()
    assert len(await world.names("TICKET")) == 250


async def test_modified_before_filter_is_respected_by_the_new_listing(world, org) -> None:
    gl, p = world.gl, org["project"]
    early = gl.add_issue(p, "Early", author=org["dev"])
    gl.clock.advance(3600)
    cutoff = gl.clock.t
    gl.clock.advance(3600)
    gl.add_issue(p, "Late", author=org["dev"])
    world.set_sync_filter("modified", {"start": None, "end": int(cutoff * 1000)}, operator="is_before", type_="datetime")
    await world.sync()
    assert await world.names("TICKET") == ["Early"]
    assert early


async def test_blocked_author_of_a_confidential_issue_loses_access(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Guest report", author=org["gus"], confidential=True)
    await world.sync()
    org["gus"].state = "blocked"
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff


async def test_upgrade_code_checkpoint_without_a_path_rewalks_once(world, org) -> None:
    """A checkpoint written by the old code has no project path: one walk, then incremental."""
    gl, p = world.gl, org["project"]
    await world.sync()
    key = generate_record_sync_point_key(Connectors.GITLAB.value, f"{p.id}-code-repository", "")
    await world.connector.record_sync_point.update_sync_point(key, {"last_commit_sha": p.branches["main"]})
    p.old_paths.append(p.path_with_namespace)
    p.path = "renamed-before-upgrade"
    world.select(p)
    world.pending_full_sync = False
    await world.sync()
    diff = await world.diff()
    assert diff.clean(), diff
    calls = len(gl.calls)
    await world.sync()
    assert not [c for c in gl.calls[calls:] if c.operation == "tree"], "walked again with nothing changed"


async def test_upgrade_malicious_attachment_record_is_never_fetched(world, org) -> None:
    """A record the old code wrote from a link that leaves /uploads/: streaming refuses it."""
    gl, p = world.gl, org["project"]
    vault = gl.add_project(org["group"], "vault", members={org["maya"]: 40}, files={"s.txt": "PRIVATE\n"})
    issue = gl.add_issue(p, "Issue", author=org["gus"])
    await world.sync()
    from app.models.entities import FileRecord, RecordGroupType, RecordType
    bad = f"{gl.base_url}/api/v4/projects/{p.id}/uploads/0123456789abcdef0123456789abcdef/../../../../projects/{vault.id}/repository/files/s.txt/raw"
    record = FileRecord(org_id=world.org_id, record_name="s.txt", record_type=RecordType.FILE, external_record_id=bad,
                        connector_name=Connectors.GITLAB, connector_id=world.connector_id, weburl=bad,
                        record_group_type=RecordGroupType.PROJECT, parent_external_record_id=str(issue.id),
                        external_record_group_id=f"{p.id}-work-items", is_file=True, extension="txt",
                        version=0, inherit_permissions=True, origin="CONNECTOR")
    await world.processor.on_new_records([(record, [])])
    with pytest.raises(HTTPException):
        await world.stream(bad)
    assert not [c for c in gl.calls if f"/projects/{vault.id}/" in c.path]


async def test_upgrade_leftover_deleted_issue_is_removed(world, org) -> None:
    """Issues deleted while the old code ran stay in PipesHub; the first sync of the new
    code (no deletion-check state yet) sweeps once and removes them."""
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Keep", author=org["dev"])
    gone = gl.add_issue(p, "Deleted under the old code", author=org["dev"])
    await world.sync()
    for suffix in ("-work-items-deletion-check",):
        key = generate_record_sync_point_key(Connectors.GITLAB.value, f"{p.id}{suffix}", "")
        await world.connector.record_sync_point.delete_sync_point(key)
    gone.deleted = True
    await world.sync_confirmed()
    assert await world.names("TICKET") == ["Keep"]


async def test_unchanged_sync_after_the_fixes_costs_little(world, org) -> None:
    """What the fixes add to a sync where nothing changed: one count each for issues and
    merge requests, and the deletion check's own reads (GraphQL batches by iid). No REST id sweep,
    no tree walk, no profile lookups."""
    gl, p = world.gl, org["project"]
    for n in range(20):
        gl.add_issue(p, f"I{n}", author=org["dev"])
    await world.sync()
    calls = len(gl.calls)
    await world.sync()
    unchanged = gl.calls[calls:]
    counts = [c for c in unchanged if c.query.get("per_page") == "1"]
    sweeps = [c for c in unchanged if c.query.get("per_page") == "100" and "order_by" not in c.query
              and c.resource.endswith(("/issues", "/merge_requests"))]
    assert len(counts) == 2, counts
    assert not sweeps, sweeps
    assert not [c for c in unchanged if c.operation == "tree" or c.resource == "/api/v4/users/:n"]


@pytest.mark.personal
async def test_personal_connector_removes_deleted_issues_and_shows_only_the_creator(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Keep", author=org["dev"])
    gone = gl.add_issue(p, "Gone", author=org["dev"])
    await world.sync()
    gone.deleted = True
    await world.sync_confirmed()
    assert await world.names("TICKET") == ["Keep"]
    assert not await world.visible_to(org["dev"].email)
    assert await world.visible_to(world.creator_email)


async def test_project_shared_with_a_group_whose_member_is_awaiting(world, org) -> None:
    gl, p = world.gl, org["project"]
    partners = gl.add_group("partners")
    pia = gl.add_user("pia", world.email("pia", "partner"))
    partners.members[pia.id] = Membership(30, state="awaiting")
    p.shared_with[partners.id] = 30
    await world.add_pipeshub_user(pia.email)
    gl.add_issue(p, "Issue", author=org["dev"])
    await world.sync()
    assert not await world.visible_to(pia.email)


async def test_an_empty_graphql_tree_removes_no_code(world, org) -> None:
    """gitlab.com answers some tree walks with an empty tree (an unresolvable ref) while the commit has files:
    the walk asks REST before it removes anything, keeps the code and reports the run incomplete."""
    p = org["project"]
    await world.sync()
    before = {ext for ext in await world.by_type("CODE_FILE") if ext.startswith(f"/{p.path_with_namespace}/")}
    assert before

    world.gl.behaviour.graphql_empty_tree = True
    error = await world.sync(full=True, expect_error=True)

    after = {ext for ext in await world.by_type("CODE_FILE") if ext.startswith(f"/{p.path_with_namespace}/")}
    assert after == before
    assert "empty file tree" in str(error)
    world.gl.behaviour.graphql_empty_tree = False
    diff = await world.diff()
    assert diff.clean(), diff


def _encoder(prefix: str) -> Callable[[str | None], str | None]:
    """The id a build before raw code ids stored for a walked entry: GitLab's encoded webPath at HEAD."""
    def enc(ext: str | None) -> str | None:
        if not ext or not ext.startswith(prefix):
            return ext
        kind, _, rest = ext[len(prefix):].partition("/HEAD/")
        return f"{prefix}{kind}/HEAD/{escape_path(rest)}"
    return enc


async def _as_older_build(world, p, stamp: dict) -> dict[str, dict]:
    """Rewrite the project's code records as an older build stored them and set the code sync point's id
    fields to ``stamp``. Returns the code records as they were."""
    prefix = f"/{p.path_with_namespace}/-/"
    enc = _encoder(prefix)
    code = {ext: d for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)}
    patches = [{"id": d["id"], "externalRecordId": enc(ext), "externalParentId": enc(d.get("externalParentId"))}
               for ext, d in code.items() if enc(ext) != ext]
    assert patches
    async with world.processor.data_store_provider.transaction() as tx:
        await tx.batch_update_nodes(patches, "records")
    key = generate_record_sync_point_key("GITLAB", f"{p.id}-code-repository", "")
    await world.connector.record_sync_point.update_sync_point(key, stamp)
    return code


async def test_upgrade_encoded_code_ids_move_in_place(world, org) -> None:
    """Records an older build keyed by GitLab's percent-encoded webPath move to the raw id in the next walk,
    on the real store: same record key, a raw twin an older compare wrote is retired, access unchanged."""
    gl, p = world.gl, org["project"]
    files = {"docs/User Guide.md": "# guide\n", "my docs/a#b.md": "# ab\n", "日本語.md": "# ja\n",
             "é.md": "# e1\n", "%C3%A9.md": "# e2\n", "é/x.md": "# e3\n", "%C3%A9/x.md": "# e4\n"}
    gl.commit(p, files)
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    enc = _encoder(prefix)
    access_before = {email: await world.visible_to(email) for email in world.users}

    # The store as the older build left it: walked ids encoded, a raw twin from an edit, a stamp for another commit.
    code = await _as_older_build(world, p, {"idScheme": f"2:{'0' * 40}:{p.path_with_namespace}"})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    guide = await world.typed(enc(f"{prefix}blob/HEAD/docs/User Guide.md"))
    twin = guide.model_copy(update={"id": str(uuid.uuid4()), "external_record_id": f"{prefix}blob/HEAD/docs/User Guide.md",
                                    "parent_external_record_id": f"{prefix}tree/HEAD/docs", "virtual_record_id": None})
    await world.processor.on_new_records([(twin, [])])
    assert await world.record(twin.external_record_id) is not None

    await world.sync()

    code = {ext: d for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)}
    assert {ext: d["id"] for ext, d in code.items()} == keys_before
    assert twin.id not in {d["id"] for d in await world.record_docs()}
    for path in files:
        assert (await world.typed(f"{prefix}blob/HEAD/{path}")).file_path == path
    assert {email: await world.visible_to(email) for email in world.users} == access_before
    stamp = f"2:{p.branches[p.default_branch]}:{p.path_with_namespace}"
    assert (await world.checkpoint(f"{p.id}-code-repository"))["idScheme"] == stamp
    diff = await world.diff()
    assert diff.clean(), diff


LOOKALIKE_FOLDERS = {"a b/x/y.md": "# ab\n", "a%20b/x/y.md": "# a20b\n"}


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_a_full_walk_keeps_look_alike_folders_apart(world, org) -> None:
    """Folder ``a b/x`` asks for the id ``a%20b/x`` (GitLab's encoding of its path) as its old one and finds
    the live record of the folder literally named ``a%20b/x`` there: not its own, so nothing moves."""
    gl, p = world.gl, org["project"]
    gl.commit(p, LOOKALIKE_FOLDERS)
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    before = {ext: d["id"] for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)}

    await world.sync(full=True)

    assert {ext: d["id"] for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)} == before
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_a_failed_move_never_lets_a_look_alike_folder_retire_another(world, org, monkeypatch) -> None:
    """The move of ``a b/x`` fails once. The literal folder ``a%20b/x`` then finds ``a b/x``'s record on its
    new id: it waits, the walk does not finish and stamps nothing, and the next attempt moves both."""
    gl, p = world.gl, org["project"]
    gl.commit(p, LOOKALIKE_FOLDERS)
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    target = f"{prefix}tree/HEAD/a b/x"
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    real = world.processor.on_records_moved
    fired: list[int] = []

    async def flaky(moves, **kw) -> None:
        if not fired and any(r.external_record_id == target for _, r, _ in moves):
            fired.append(1)
            raise RuntimeError("graph write timed out")
        await real(moves, **kw)

    monkeypatch.setattr(world.processor, "on_records_moved", flaky)
    await world.sync()  # the failed walk falls back to the compare, which reports no problem

    assert fired
    assert keys_before[target] in {d["id"] for d in (await world.live_docs()).values()}
    point = await world.checkpoint(f"{p.id}-code-repository")
    assert not str(point.get("idScheme") or "").startswith("2:")

    key = generate_record_sync_point_key("GITLAB", f"{p.id}-code-repository", "")
    await world.connector.record_sync_point.update_sync_point(key, {"idSchemeTriedAt": 0})  # a day later
    await world.sync()

    assert {ext: d["id"] for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)} == keys_before
    point = await world.checkpoint(f"{p.id}-code-repository")
    assert point["idScheme"] == f"2:{p.branches[p.default_branch]}:{p.path_with_namespace}"
    diff = await world.diff()
    assert diff.clean(), diff


async def test_an_upgrade_of_unusual_paths_keeps_keys_access_and_reindexes_at_most_once(world, org) -> None:
    """Unusual paths, a raw twin and the stale encoded record of a file an older compare failed to delete:
    one sync keeps every key, removes the twin and the stale record, leaves access unchanged, writes the
    stamp as a string, and sends at most one index event per moved file."""
    gl, p = world.gl, org["project"]
    files = {"R&D (FP)/q?.md": "# rd\n", "emoji 🚀/x y.md": "# em\n", "C++ notes.md": "# cpp\n", "100%.md": "# pct\n",
             "a b/c d/e.md": "# e\n", "é/n.md": "# n\n", "gone #1.md": "# gone\n", "ok.md": "# ok\n"}
    gl.commit(p, files)
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    enc = _encoder(prefix)
    access_before = {email: await world.visible_to(email) for email in world.users}
    key = generate_record_sync_point_key("GITLAB", f"{p.id}-code-repository", "")
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    walked = await world.typed(enc(f"{prefix}blob/HEAD/emoji 🚀/x y.md"))
    twin = walked.model_copy(update={"id": str(uuid.uuid4()), "external_record_id": f"{prefix}blob/HEAD/emoji 🚀/x y.md",
                                     "parent_external_record_id": f"{prefix}tree/HEAD/emoji 🚀", "virtual_record_id": None})
    await world.processor.on_new_records([(twin, [])])
    gl.commit(p, {"gone #1.md": None})
    # The older compare looked the deletion up by the raw id and left the encoded record behind.
    await world.connector.record_sync_point.update_sync_point(key, {"last_commit_sha": p.branches[p.default_branch]})
    world.producer.events.clear()

    await world.sync(index=False)
    updates = world.producer.of_type("updateRecord") + world.producer.of_type("newRecord")
    await world.index()

    gone = f"{prefix}blob/HEAD/gone #1.md"
    want = {ext: k for ext, k in keys_before.items() if ext != gone}
    assert {ext: d["id"] for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)} == want
    assert twin.id not in {d["id"] for d in await world.record_docs()}
    for path in set(files) - {"gone #1.md"}:
        assert (await world.typed(f"{prefix}blob/HEAD/{path}")).file_path == path
    for email, seen in access_before.items():
        assert await world.visible_to(email) == seen - {gone}, email
    point = await world.checkpoint(f"{p.id}-code-repository")
    assert point["idScheme"] == f"2:{p.branches[p.default_branch]}:{p.path_with_namespace}"
    assert len(updates) <= len([ext for ext in want if "/blob/" in ext and enc(ext) != ext])
    diff = await world.diff()
    assert diff.clean(), diff


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_an_upgrade_move_moves_no_stored_blobs(world, org, monkeypatch) -> None:
    """Moving a record from its encoded id to its raw id changes no name, so its storage path stays: no
    blob move. A child still naming its moved parent's old id would get an old path without that folder."""
    from app.connectors.core.base.data_processor.storage_cleanup import (
        StorageCleanupHelper,
    )

    gl, p = world.gl, org["project"]
    gl.commit(p, {"my docs/sub dir/c d.md": "# c\n", "é/x.md": "# e\n", "x.md": "# root\n"})
    await world.sync()
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    blob_moves: list[tuple[str, str]] = []

    async def recording(self, org_id, old_path, new_path, **_) -> dict[str, int]:
        blob_moves.append((old_path, new_path))
        return {"moved": 0}

    monkeypatch.setattr(StorageCleanupHelper, "move_record_tree", recording)
    await world.sync()

    prefix = f"/{p.path_with_namespace}/-/"
    assert {ext: d["id"] for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)} == {
        ext: d["id"] for ext, d in code.items()}
    assert blob_moves == []


LOOKALIKE_FILES = {"a b/x/y.md": "# ab\n", "a%20b/x/y.md": "# a20b\n"}


def _record_blob_moves(monkeypatch) -> list[tuple[str, str, object]]:
    from app.connectors.core.base.data_processor.storage_cleanup import (
        StorageCleanupHelper,
    )

    moves: list[tuple[str, str, object]] = []

    async def recording(self, org_id, old_path, new_path, **kw) -> dict[str, int]:
        moves.append((old_path, new_path, kw.get("virtual_record_id") or kw.get("virtual_record_ids")))
        return {"moved": 0}

    monkeypatch.setattr(StorageCleanupHelper, "move_record_tree", recording)
    return moves


async def _code_keys(world, p) -> dict[str, str]:
    prefix = f"/{p.path_with_namespace}/-/"
    return {ext: d["id"] for ext, d in (await world.live_docs()).items() if ext.startswith(prefix)}


async def _visible_keys(world) -> dict[str, set[str]]:
    """Per user, the record keys (a move changes external ids, not keys) they can read."""
    by_ext = {d["externalRecordId"]: d["id"] for d in await world.record_docs()}
    return {email: {by_ext[e] for e in await world.visible_to(email)} for email in world.users}


async def _misparented(world, p) -> list[str]:
    """Code records whose folder edge is not exactly the one from the record on their parent id."""
    keys = await _code_keys(world, p)
    docs = {d["externalRecordId"]: d for d in await world.record_docs()}
    wrong = []
    for ext, key in keys.items():
        parent = docs[ext].get("externalParentId")
        edges = await world.graph.get_edges_to_node(f"records/{key}", "nodeRelations", raise_on_error=True)
        drawn = sorted(str(e.get("_from") or e.get("from_id") or "").split("/")[-1] for e in edges
                       if e.get("relationshipType") == "PARENT_CHILD")
        if parent and drawn != [keys.get(parent)]:
            wrong.append(ext)
    return wrong


async def _forget_id_check(world, p) -> None:
    key = generate_record_sync_point_key("GITLAB", f"{p.id}-code-repository", "")
    await world.connector.record_sync_point.update_sync_point(
        key, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_older_unencoded_folder_links_keep_look_alikes_apart(world, org) -> None:
    """Every id raw, folder links as an older build's compare wrote them (unencoded): the literal folder
    a%20b/x's link reads as 'a b/x' once decoded. The forced walk keeps every record, key and folder edge."""
    gl, p = world.gl, org["project"]
    gl.commit(p, LOOKALIKE_FILES)
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    before = await _code_keys(world, p)
    patches = [{"id": d["id"], "webUrl": "https://gitlab.example.com" + ext.replace("/-/tree/HEAD/", "/-/tree/main/", 1)}
               for ext, d in (await world.live_docs()).items() if ext.startswith(prefix + "tree/HEAD/")]
    async with world.processor.data_store_provider.transaction() as tx:
        await tx.batch_update_nodes(patches, "records")
    await _forget_id_check(world, p)

    await world.sync()

    assert str((await world.checkpoint(f"{p.id}-code-repository")).get("idScheme") or "").startswith("2:")
    assert await _code_keys(world, p) == before
    assert not await _misparented(world, p)


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_a_file_whose_folder_waits_is_written_under_its_own_folder(world, org, monkeypatch) -> None:
    """Git's order meets '%C3%A9/...' before 'é/...'. In an older build's store é/x sits on %C3%A9/x, the raw id
    of the folder literally named so, whose move waits until é/x has left. Its file y.md waits too: every
    record keeps its key, y.md hangs under its own folder (edge and parent id), and no blob moves."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {"é/x/z.md": "# z\n", "%C3%A9/x/y.md": "# y\n"})
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    access_before = await _visible_keys(world)
    moves = _record_blob_moves(monkeypatch)

    await world.sync(index=False)

    assert await _code_keys(world, p) == keys_before
    assert (await world.record(f"{prefix}blob/HEAD/%C3%A9/x/y.md")).parent_external_record_id == f"{prefix}tree/HEAD/%C3%A9/x"
    assert not await _misparented(world, p)
    assert await _visible_keys(world) == access_before
    assert not [m for m in moves if m[0] != m[1]], moves
    await world.sync(full=True, index=False)
    assert not await _misparented(world, p)


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_a_look_alike_on_the_old_parent_id_gives_no_foreign_blob_move(world, org, monkeypatch) -> None:
    """The page holding 'a b/x/y.md' cannot read the store, so y.md is not moved, while the literal folder moves
    onto a%20b/x, the id y.md's record still names as its parent. On the next attempt y.md is pointed at its own
    folder first: no blob move may take another file's stored path (an unindexed file's move takes its whole
    old prefix)."""
    gl, p = world.gl, org["project"]
    gl.commit(p, {**LOOKALIKE_FILES, "y.md": "# root y\n"})
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    child = f"{prefix}blob/HEAD/a b/x/y.md"
    async with world.processor.data_store_provider.transaction() as tx:
        await tx.batch_update_nodes([{"id": keys_before[child], "virtualRecordId": None}], "records")
    real = world.processor.get_records_by_external_ids
    fired: list[int] = []

    async def flaky(connector_id, ids, *a, **kw) -> dict:
        if not fired and _encoder(prefix)(child) in ids:
            fired.append(1)
            raise RuntimeError("graph read timed out")
        return await real(connector_id, ids, *a, **kw)

    monkeypatch.setattr(world.processor, "get_records_by_external_ids", flaky)
    await world.sync(index=False)
    assert fired
    monkeypatch.setattr(world.processor, "get_records_by_external_ids", real)
    moves = _record_blob_moves(monkeypatch)
    key = generate_record_sync_point_key("GITLAB", f"{p.id}-code-repository", "")
    await world.connector.record_sync_point.update_sync_point(key, {"idSchemeTriedAt": 0})  # a day later

    await world.sync(index=False)

    assert await _code_keys(world, p) == keys_before
    assert not [m for m in moves if m[0] != m[1]], moves
    assert not await _misparented(world, p)


@pytest.mark.parametrize("page", [1, 2, 3, 100])
async def test_look_alike_files_plan_no_blob_move_from_a_short_path(world, org, monkeypatch, page) -> None:
    """Files 'a b/x.md' and 'a%20b/x.md' and a root 'x.md', no fault: no move may name a path other than the
    record's own (one taken from the root x.md would carry its stored documents away)."""
    world.gl.behaviour.graphql_tree_page_size = page
    gl, p = world.gl, org["project"]
    gl.commit(p, {"a b/x.md": "# ab\n", "a%20b/x.md": "# a20b\n", "x.md": "# root\n"})
    await world.sync()
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    async with world.processor.data_store_provider.transaction() as tx:
        await tx.batch_update_nodes([{"id": k, "virtualRecordId": None} for e, k in keys_before.items()
                                     if "/blob/HEAD/a" in e], "records")
    moves = _record_blob_moves(monkeypatch)

    await world.sync(index=False)

    assert await _code_keys(world, p) == keys_before
    assert not [m for m in moves if m[0] != m[1]], moves
    assert not await _misparented(world, p)


@pytest.mark.behaviour(graphql_tree_page_size=1)
async def test_twin_folders_an_older_compare_left_are_retired_without_blob_moves(world, org, monkeypatch) -> None:
    """An older build's compare created a raw folder next to every encoded one. Each folder's move waits for the
    end of the walk (its raw id is held by its twin): every key of the encoded records is kept, the twins
    retired, no blob move changes a path, access by key is unchanged and the store matches GitLab."""
    gl, p = world.gl, org["project"]
    files = {"g h/a b/c d/f.md": "# f\n", "g h/a b/g.md": "# g\n", "g h/top.md": "# t\n", "plain/é/n.md": "# n\n"}
    gl.commit(p, files)
    await world.sync()
    prefix = f"/{p.path_with_namespace}/-/"
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    enc = _encoder(prefix)
    twins = []
    for folder in ("g h", "g h/a b", "g h/a b/c d", "plain/é"):
        ext = f"{prefix}tree/HEAD/{folder}"
        walked = await world.typed(enc(ext))
        parent = folder.rpartition("/")[0]
        twins.append(walked.model_copy(update={
            "id": str(uuid.uuid4()), "external_record_id": ext,
            "parent_external_record_id": f"{prefix}tree/HEAD/{parent}" if parent else None,
            "weburl": "https://gitlab.example.com" + ext.replace("/-/tree/HEAD/", "/-/tree/main/", 1),
            "external_revision_id": "", "virtual_record_id": None}))
    await world.processor.on_new_records([(t, []) for t in twins])
    access_before = await _visible_keys(world)
    moves = _record_blob_moves(monkeypatch)

    await world.sync(index=False)

    assert await _code_keys(world, p) == keys_before
    twin_ids = {t.id for t in twins}
    assert not [m for m in moves if m[0] != m[1]], moves
    point = await world.checkpoint(f"{p.id}-code-repository")
    assert point["idScheme"] == f"2:{p.branches[p.default_branch]}:{p.path_with_namespace}"
    assert await _visible_keys(world) == {e: ks - twin_ids for e, ks in access_before.items()}
    assert not await _misparented(world, p)
    diff = await world.diff()
    assert diff.clean(), diff


UPGRADE_POOL = ["a b/x.md", "a%20b/x.md", "a b/x/y.md", "a%20b/x/y.md", "é/x.md", "%C3%A9/x.md", "é.md", "%C3%A9.md",
                "q?/x.md", "q%3F/x.md", "my docs/sub dir/c.md", "my docs/a#b.md", "100%.md", "100%25.md",
                "日本/語.md", "%E6%97%A5%E6%9C%AC/語.md", "C++ notes.md", "R&D (FP)/q?.md", "deep a/b c/d e/f g/h.md",
                "Plain/A b.md"]
_SEED = __import__("os").environ.get("GITLAB_SIM_CODE_WORLD_SEED")


@pytest.mark.parametrize("seed", range(int(_SEED), int(_SEED) + 8) if _SEED else [880101, 880103, 880105, 880107])
@pytest.mark.behaviour(graphql_tree_page_size=3)
async def test_a_generated_upgrade_world_keeps_keys_access_and_folder_edges(world, org, monkeypatch, seed) -> None:
    """Look-alike paths stored by an older build under encoded ids, in git's order: every key, every user's
    access by key and every folder edge kept, the stamp written, no blob move, and the store matches GitLab.
    GITLAB_SIM_CODE_WORLD_SEED runs 8 fresh seeds."""
    import random

    rng = random.Random(seed)
    gl, p = world.gl, org["project"]
    gl.commit(p, {f: f"# {f}\n" for f in sorted(rng.sample(UPGRADE_POOL, rng.randint(4, 12)))})
    await world.sync()
    code = await _as_older_build(world, p, {"idScheme": "", "idSchemeEncoded": False, "idSchemeTriedAt": 0})
    keys_before = {ext: d["id"] for ext, d in code.items()}
    access_before = await _visible_keys(world)
    moves = _record_blob_moves(monkeypatch)

    await world.sync(index=False)

    assert str((await world.checkpoint(f"{p.id}-code-repository")).get("idScheme") or "").startswith("2:")
    assert await _code_keys(world, p) == keys_before
    assert await _visible_keys(world) == access_before
    assert not await _misparented(world, p)
    assert not [m for m in moves if m[0] != m[1]], moves
    diff = await world.diff()
    assert diff.clean(), diff
