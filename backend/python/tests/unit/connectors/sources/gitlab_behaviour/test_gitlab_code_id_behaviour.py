"""Code paths GitLab percent-encodes (spaces, non-ASCII, ``#``, ``%``, ``?``) are keyed once, by the raw path.

GitLab's ``paginatedTree`` names each entry by an encoded ``webPath`` (live: ``with space`` ->
``with%20space``), while the compare API gives raw paths. Ids are built from the raw ``path`` in
both. Records an older build stored under the encoded id are moved in place by the walk (same
record key), once per project: the checkpoint carries a stamp "2:<sha>:<path>" saying the ids
were checked at that commit.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING

import gitlab_server_fake as fake
import pytest
from gitlab_server_fake import BASE_URL, blob_sha, gitlab_escape_path
from gitlab_store_fakes import FakeDataStore
from gitlab_world import WEB, blob, build_acme, tree, web_mr_ids
from test_gitlab_content_behaviour import body_of
from test_gitlab_full_sync_unlink_behaviour import full_sync

from app.config.constants.arangodb import MimeTypes
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.gitlab.repos import ReposSync
from app.models.entities import Record

if TYPE_CHECKING:
    from gitlab_store_fakes import FakeCheckpointStore, FakeRecordsDb

KEY = f"GITLAB/{WEB}-code-repository/"
WEB_CODE = {blob("README.md"), blob("src/app.py"), blob("src/util/helpers.py")}
SPECIAL = {
    "docs/User Guide.md": "# guide\n",
    "docs/日本語.md": "# ja\n",
    "my docs/a#b.md": "# ab\n",
    "100%.md": "# pct\n",
    "q?.md": "# q\n",
    "C++ notes.md": "# cpp\n",
    "emoji 🚀.md": "# rocket\n",
}
# A file named like another file's encoding, flat and nested.
LOOKALIKES = {
    "é.md": "# e1\n", "%C3%A9.md": "# e2\n",
    "q?/x.md": "# q1\n", "q%3F/x.md": "# q2\n",
    "é/x.md": "# e3\n", "%C3%A9/x.md": "# e4\n",
}
EMPTY_TREE = {"data": {"project": {"name": "web", "repository": {"rootRef": "main", "paginatedTree": {
    "nodes": [{"trees": {"nodes": []}, "blobs": {"nodes": []}}],
    "pageInfo": {"endCursor": None, "hasNextPage": False},
}}}}}
DAY_MS = 24 * 3600 * 1000


def enc(external_id: str) -> str:
    """The id a build before the fix stored for a walked entry: GitLab's encoded ``webPath`` at HEAD."""
    for kind in ("blob", "tree"):
        marker = f"/-/{kind}/HEAD/"
        if marker in external_id:
            head, tail = external_id.split(marker, 1)
            return f"{head}{marker}{gitlab_escape_path(tail)}"
    return external_id


def as_old_build(db: FakeRecordsDb, checkpoints: FakeCheckpointStore, *, keep_stamp: bool = False) -> None:
    """Leave the store as a build before the fix left it after a HEAD walk: every code record of acme/web
    under GitLab's encoded id (parents too), record keys unchanged, and no id stamp."""
    records = {}
    for ext, rec in db.records.items():
        if ext.startswith("/acme/web/-/"):
            rec.external_record_id = enc(ext)
            if rec.parent_external_record_id:
                rec.parent_external_record_id = enc(rec.parent_external_record_id)
        records[rec.external_record_id] = rec
    db.records = records
    db.record_permissions = {enc(ext): perms for ext, perms in db.record_permissions.items()}
    if not keep_stamp:
        for field in ("idScheme", "idSchemeEncoded", "idSchemeTriedAt"):
            checkpoints.points[KEY].pop(field, None)


def add_raw_twin(db: FakeRecordsDb, path: str) -> str:
    """The second record an older build's compare wrote for an edited file: same path, raw id, new key."""
    walked = db.records[enc(blob(path))]
    parent = path.rpartition("/")[0]
    twin = walked.model_copy(update={
        "id": str(uuid.uuid4()), "external_record_id": blob(path),
        "parent_external_record_id": tree(parent) if parent else None,
    })
    db.records[blob(path)] = twin
    return twin.id


def copies(db: FakeRecordsDb, path: str) -> list[str]:
    """The ids of every live code record of acme/web for one repository path."""
    return sorted(ext for ext, r in db.by_type("CODE_FILE").items()
                  if ext.startswith("/acme/web/") and r.file_path == path and not r.is_deleted)


def keys(db: FakeRecordsDb) -> dict[str, str]:
    return {ext: r.id for ext, r in db.records.items() if ext.startswith("/acme/web/")}


def web_walks(gitlab: fake.FakeGitLab) -> int:
    return len([r for r in gitlab.calls("POST", r"^/api/graphql$") if b'"acme/web"' in r.body])


def stamp_of(checkpoints: FakeCheckpointStore) -> object:
    return checkpoints.points.get(KEY, {}).get("idScheme")


def valid_stamp(gitlab: fake.FakeGitLab) -> str:
    return f"2:{gitlab.projects[WEB].head.sha}:acme/web"


@pytest.fixture
def id_scans(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Counts the reads of every stored code id (the check for encoded ids)."""
    scans: list[int] = []
    real = FakeDataStore.get_nodes_by_filters

    async def counting(self, collection, filters, return_fields=None, **kw) -> list:
        if return_fields == ["_key", "externalRecordId", "isDeleted"] and "recordType" in filters:  # the exact scan
            scans.append(1)
        return await real(self, collection, filters, return_fields, **kw)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", counting)
    return scans


async def synced_with(harness, gitlab, files: dict[str, str]) -> None:
    build_acme(gitlab)
    gitlab.change_files(WEB, write=files)
    await harness.sync()


# ---------------------------------------------------------------- one record per path


async def test_an_edited_file_with_a_space_keeps_one_record(harness, gitlab, db) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    for path in SPECIAL:
        assert copies(db, path) == [blob(path)]
    guide_id = db.records[blob("docs/User Guide.md")].id

    gitlab.change_files(WEB, write={"docs/User Guide.md": "# v2\n"})
    await harness.sync()

    assert copies(db, "docs/User Guide.md") == [blob("docs/User Guide.md")]
    guide = db.records[blob("docs/User Guide.md")]
    assert guide.id == guide_id
    assert guide.external_revision_id == blob_sha(b"# v2\n")
    assert tree("my docs") in db.records


async def test_renamed_and_deleted_files_with_special_characters_leave_nothing_behind(harness, gitlab, db) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    ja_id = db.records[blob("docs/日本語.md")].id

    gitlab.change_files(WEB, rename={"docs/日本語.md": "docs/日本語2.md"}, delete=("my docs/a#b.md", "100%.md"))
    await harness.sync()

    assert copies(db, "docs/日本語.md") == []
    assert copies(db, "docs/日本語2.md") == [blob("docs/日本語2.md")]
    assert db.records[blob("docs/日本語2.md")].id == ja_id
    assert copies(db, "my docs/a#b.md") == []
    assert copies(db, "100%.md") == []
    assert tree("my docs") not in db.records
    assert not [ext for ext in db.records if "%" in ext and ext.startswith("/acme/web/")]


async def test_a_merge_request_links_a_changed_file_with_a_space(harness, gitlab, db) -> None:
    build_acme(gitlab)
    gitlab.change_files(WEB, write={"docs/User Guide.md": "# guide\n"})
    gitlab.add_merge_request(
        WEB, 1, "Edit the guide", "2026-09-01T11:00:00Z", notes=[], commits=[],
        changes=[{"new_path": "docs/User Guide.md", "old_path": "docs/User Guide.md", "diff": "@@ -1 +1 @@",
                  "new_file": False, "deleted_file": False}],
    )
    connector = await harness.sync()

    mr = db.records[next(iter(web_mr_ids(1)))]
    await body_of(await connector.stream_record(mr))

    assert db.pr_links[mr.external_record_id] == [blob("docs/User Guide.md")]


async def test_a_default_branch_walk_pins_the_commit_without_reindexing(harness, gitlab, db) -> None:
    build_acme(gitlab)
    head = gitlab.projects[WEB].head.sha

    await harness.sync()

    app = db.records[blob("src/app.py")]
    assert app.commit_sha == head
    assert app.weburl == f"{BASE_URL}/acme/web/-/blob/{head}/src/app.py"
    # A folder links to the branch it shows, not the commit the walk read.
    assert db.records[tree("src")].weburl == f"{BASE_URL}/acme/web/-/tree/HEAD/src"
    # Pinning a stored record to a commit is not a content change: nothing is queued for indexing.
    unpinned = app.model_copy(update={"commit_sha": None})
    assert DataSourceEntitiesProcessor._content_changed(app, unpinned) is False


# ---------------------------------------------------------------- moving encoded records (upgrade)


async def test_encoded_code_ids_are_moved_once_and_keep_their_key(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, {**SPECIAL, **LOOKALIKES})
    before = keys(db)
    as_old_build(db, checkpoints)
    assert any("%" in ext for ext in db.records)
    twin = add_raw_twin(db, "docs/User Guide.md")
    walks = web_walks(gitlab)

    await harness.sync()

    assert keys(db) == before
    for path in [*SPECIAL, *LOOKALIKES]:
        assert copies(db, path) == [blob(path)]
    assert twin in db.retired
    assert db.records[blob("%C3%A9/x.md")].parent_external_record_id == tree("%C3%A9")
    assert db.records[blob("é/x.md")].parent_external_record_id == tree("é")
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert web_walks(gitlab) > walks

    walks = web_walks(gitlab)
    await harness.sync()

    assert web_walks(gitlab) == walks
    assert keys(db) == before


async def test_a_child_moved_before_its_parent_ends_with_one_record(harness, gitlab, db, checkpoints,
                                                                   monkeypatch) -> None:
    nested = {"my docs/a#b.md": "# ab\n", "my docs/sub dir/c.md": "# c\n"}
    await synced_with(harness, gitlab, nested)
    before = keys(db)
    as_old_build(db, checkpoints)
    real = fake._recursive_entries
    monkeypatch.setattr(fake, "_recursive_entries", lambda *a: list(reversed(real(*a))))

    await harness.sync()

    assert keys(db) == before
    assert db.records[blob("my docs/sub dir/c.md")].parent_external_record_id == tree("my docs/sub dir")
    assert db.records[tree("my docs/sub dir")].parent_external_record_id == tree("my docs")
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_identity_is_decided_by_stored_path_not_name(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    await synced_with(harness, gitlab, LOOKALIKES)
    before = keys(db)
    as_old_build(db, checkpoints)

    async def untyped(record_ids: list[str], **_: object) -> dict[str, Record]:
        return {r.id: Record.model_validate(r.model_dump(include=set(Record.model_fields)))
                for r in db.records.values() if r.id in record_ids}

    # A stored file whose path cannot be read is not taken for the walked one: it is written anew.
    monkeypatch.setattr(db, "get_typed_records_by_ids", untyped)
    await harness.sync()

    for path in LOOKALIKES:
        assert copies(db, path) == [blob(path)]
        assert db.records[blob(path)].id != before[blob(path)]
    # Folders are matched by their stored link, so their keys are kept.
    for folder in ("é", "%C3%A9", "q?", "q%3F"):
        assert db.records[tree(folder)].id == before[tree(folder)]


async def test_a_trashed_encoded_record_is_not_moved(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    trashed = db.records[enc(blob("docs/User Guide.md"))]
    trashed.is_deleted = True

    await harness.sync()

    assert db.records[enc(blob("docs/User Guide.md"))] is trashed
    assert trashed.is_deleted
    assert copies(db, "docs/User Guide.md") == [blob("docs/User Guide.md")]
    assert db.records[blob("docs/User Guide.md")].id != trashed.id
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_a_stale_holder_is_deleted_before_the_deferred_move(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, {"é.md": "# e\n", "%C3%A9.md": "# pct\n"})
    before = keys(db)
    as_old_build(db, checkpoints)
    # é.md is deleted; the older build's compare looked up the raw id and left the encoded record behind.
    head = gitlab.change_files(WEB, delete=("é.md",))
    checkpoints.points[KEY]["last_commit_sha"] = head

    await harness.sync()

    assert copies(db, "é.md") == []
    assert copies(db, "%C3%A9.md") == [blob("%C3%A9.md")]
    assert db.records[blob("%C3%A9.md")].id == before[blob("%C3%A9.md")]
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_a_holder_another_walked_file_still_claims_fails_the_walk(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, {"é.md": "# e\n", "%C3%A9.md": "# pct\n"})
    as_old_build(db, checkpoints)
    # é.md's stored record does not read as é.md, so it is not moved and keeps the id %C3%A9.md needs.
    db.records[enc(blob("é.md"))].file_path = "elsewhere.md"

    await harness.sync()

    assert enc(blob("%C3%A9.md")) in db.records, "an incomplete walk removes nothing"
    assert stamp_of(checkpoints) is None


# ---------------------------------------------------------------- when the walk runs, and the stamp


async def test_a_project_without_encoded_ids_is_stamped_without_a_walk(harness, gitlab, db, checkpoints,
                                                                     id_scans) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points[KEY].pop("idScheme")  # a checkpoint written before the stamp existed
    gitlab.change_files(WEB, write={"README.md": "# v2\n"})
    walks, writes = web_walks(gitlab), len(checkpoints.writes)

    await harness.sync()

    assert web_walks(gitlab) == walks
    assert id_scans == [1]
    assert db.records[blob("README.md")].external_revision_id == blob_sha(b"# v2\n")
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    stamped = [data for key, data in checkpoints.writes[writes:] if key == KEY]
    # The stamp is written alone first (nothing else in the checkpoint is touched), then carried by the incremental.
    assert set(stamped[0]) == {"idScheme", "idSchemeEncoded"}


async def test_an_encoded_id_in_the_trash_alone_forces_no_walk(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, {"docs/User Guide.md": "# guide\n"})
    checkpoints.points[KEY].pop("idScheme")
    # A record in the trash is never moved (it keeps its id), so it alone must not force a walk on every run.
    walked = db.records[blob("docs/User Guide.md")]
    db.records[enc(blob("docs/User Guide.md"))] = walked.model_copy(update={
        "id": str(uuid.uuid4()), "external_record_id": enc(blob("docs/User Guide.md")), "is_deleted": True,
    })
    walks = web_walks(gitlab)

    await harness.sync()

    assert web_walks(gitlab) == walks
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_stamping_does_not_touch_the_exclude_meaning(harness, gitlab, checkpoints) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points[KEY].pop("idScheme")
    checkpoints.points[KEY]["exclude_meaning"] = "as-stored"

    await harness.sync()  # same head: only the stamp is written

    assert checkpoints.points[KEY]["exclude_meaning"] == "as-stored"
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_an_unreadable_store_walks_instead_of_stamping(harness, gitlab, checkpoints, monkeypatch) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points[KEY].pop("idScheme")
    real = FakeDataStore.get_nodes_by_filters

    async def failing(self, collection, filters, return_fields=None, **kw) -> list:
        if return_fields == ["_key", "externalRecordId", "isDeleted"] and "recordType" in filters:  # the exact scan
            raise ConnectionError("graph unavailable")
        return await real(self, collection, filters, return_fields, **kw)

    monkeypatch.setattr(FakeDataStore, "get_nodes_by_filters", failing)
    walks = web_walks(gitlab)

    await harness.sync()

    assert web_walks(gitlab) == walks + 1
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_a_failed_id_walk_never_freezes_code(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    head = gitlab.change_files(WEB, write={"README.md": "# v2\n"})
    gitlab.graphql_page_size = 2
    gitlab.fail("POST", r"^/api/graphql$", 500, body_contains=f'"branch":"{head}","afterCursor":"4"')
    walks = web_walks(gitlab)

    await harness.sync()

    # The walk read two pages, then gave up on the third: no second walk in that run.
    assert web_walks(gitlab) == walks + 2 + 3
    # The incremental ran from the old checkpoint and moved it on, without the stamp.
    assert checkpoints.code_checkpoint(WEB) == head
    assert db.records[blob("README.md")].external_revision_id == blob_sha(b"# v2\n")
    assert stamp_of(checkpoints) is None
    assert checkpoints.points[KEY]["idSchemeEncoded"] is True
    # Nothing was removed: the special files the walk did not reach are still stored.
    for path in SPECIAL:
        assert len(copies(db, path)) == 1

    head = gitlab.change_files(WEB, write={"README.md": "# v3\n"})
    walks = web_walks(gitlab)
    await harness.sync()  # inside the day: no walk

    assert web_walks(gitlab) == walks
    assert checkpoints.code_checkpoint(WEB) == head
    assert stamp_of(checkpoints) is None

    checkpoints.points[KEY]["idSchemeTriedAt"] -= DAY_MS
    gitlab.clear_faults()
    await harness.sync()  # a day later the walk completes and stamps

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    for path in SPECIAL:
        assert copies(db, path) == [blob(path)]


async def test_a_run_inside_the_window_neither_stamps_nor_scans(harness, gitlab, db, checkpoints, id_scans) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    gitlab.fail("POST", r"^/api/graphql$", 500, body_contains='"acme/web"')
    await harness.sync()
    assert id_scans == [1]
    walks = web_walks(gitlab)

    head = gitlab.change_files(WEB, write={"README.md": "# v2\n"})
    await harness.sync()
    await harness.sync()

    assert id_scans == [1]
    assert web_walks(gitlab) == walks
    assert checkpoints.code_checkpoint(WEB) == head
    assert stamp_of(checkpoints) is None


async def test_a_failed_forced_walk_is_not_followed_by_a_full_walk(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    old_head = checkpoints.code_checkpoint(WEB)
    gitlab.change_files(WEB, write={"README.md": "# v2\n"})
    gitlab.fail("POST", r"^/api/graphql$", 500, body_contains='"acme/web"')
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/repository/compare$", 500)
    walks = web_walks(gitlab)

    connector = await harness.sync_incomplete()

    assert web_walks(gitlab) == walks + 3  # one page, three attempts, and no fallback walk
    assert checkpoints.code_checkpoint(WEB) == old_head
    assert any("changes since" in p for p in connector.sync_problems)


async def test_the_holders_of_a_page_are_read_in_one_call(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    reads: list[list[str]] = []
    real = db.get_records_by_external_ids

    async def recording(connector_id: str, external_record_ids: list[str]) -> dict:
        reads.append(list(external_record_ids))
        return await real(connector_id, external_record_ids)

    monkeypatch.setattr(db, "get_records_by_external_ids", recording)
    await harness.sync()

    special_blobs = {blob(p) for p in SPECIAL} - {enc(blob(p)) for p in SPECIAL}
    holder_reads = [r for r in reads if set(r) & special_blobs]
    assert len(holder_reads) == 1
    assert set(holder_reads[0]) >= special_blobs


async def test_the_attempt_is_stamped_before_the_walk(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    seen_at_walk: list[dict] = []
    real = fake.FakeGitLab._graphql

    def graphql(self, req) -> object:
        seen_at_walk.append(dict(checkpoints.points[KEY]))
        return real(self, req)

    monkeypatch.setattr(fake.FakeGitLab, "_graphql", graphql)
    await harness.sync()

    assert seen_at_walk[0]["idSchemeEncoded"] is True
    assert isinstance(seen_at_walk[0]["idSchemeTriedAt"], int)


@pytest.mark.parametrize("moved", ["sha", "path"])
async def test_a_rollback_and_roll_forward_rekeys_without_an_explicit_walk(harness, gitlab, db, checkpoints,
                                                                           moved) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    before = keys(db)
    # An older build ran: its walk wrote encoded ids, and its checkpoint write moved the sha (an incremental)
    # or the path the stamp is tied to (a rename), leaving our stamp in place.
    as_old_build(db, checkpoints, keep_stamp=True)
    if moved == "sha":
        checkpoints.points[KEY]["last_commit_sha"] = gitlab.change_files(WEB, write={"README.md": "# v2\n"})
    else:
        checkpoints.points[KEY]["idScheme"] = f"2:{gitlab.projects[WEB].head.sha}:acme/old-web"

    await harness.sync()

    assert keys(db) == before
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    gitlab.change_files(WEB, write={"docs/User Guide.md": "# v2\n"}, rename={"docs/日本語.md": "docs/日本語2.md"},
                        delete=("my docs/a#b.md",))
    await harness.sync()
    assert copies(db, "docs/User Guide.md") == [blob("docs/User Guide.md")]
    assert copies(db, "docs/日本語.md") == []
    assert copies(db, "docs/日本語2.md") == [blob("docs/日本語2.md")]
    assert copies(db, "my docs/a#b.md") == []


# ---------------------------------------------------------------- an empty tree answer


async def test_an_empty_tree_answer_for_a_branch_with_files_removes_nothing(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points.pop(KEY)  # a walk, as after a project rename or a full sync's reset
    gitlab.fail("POST", r"^/api/graphql$", 200, body=EMPTY_TREE, body_contains='"acme/web"')

    connector = await harness.sync_incomplete()

    assert {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/web")} == WEB_CODE
    assert checkpoints.code_checkpoint(WEB) is None
    assert [p for p in connector.sync_problems if "empty file tree" in p] == [
        "code of project acme/web: GitLab returned an empty file tree for a commit that has files "
        "(or it could not be checked); existing records kept",
    ]


@pytest.mark.parametrize("status", [500, 404])
async def test_the_guard_keeps_records_when_the_tree_check_fails(harness, gitlab, db, checkpoints, status) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points.pop(KEY)
    gitlab.fail("POST", r"^/api/graphql$", 200, body=EMPTY_TREE, body_contains='"acme/web"')
    gitlab.fail("GET", rf"^/api/v4/projects/{WEB}/repository/tree$", status)

    connector = await harness.sync_incomplete()

    assert {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/web")} == WEB_CODE
    assert checkpoints.code_checkpoint(WEB) is None
    assert len([p for p in connector.sync_problems if "acme/web" in p]) == 1


async def test_an_empty_repository_still_syncs(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    await harness.sync()
    head = gitlab.change_files(WEB, delete=tuple(gitlab.projects[WEB].head.files))
    checkpoints.points.pop(KEY)

    await harness.sync()

    assert not [ext for ext in db.records if ext.startswith("/acme/web/-/")]
    assert checkpoints.code_checkpoint(WEB) == head


async def test_a_guard_event_does_not_hide_a_later_failed_walk(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points.pop(KEY)
    gitlab.fail("POST", r"^/api/graphql$", 200, body=EMPTY_TREE, body_contains='"acme/web"', times=1)
    connector = await harness.sync_incomplete()
    assert any("empty file tree" in p for p in connector.sync_problems)

    gitlab.fail("POST", r"^/api/graphql$", 500, body_contains='"acme/web"')
    removed = await full_sync(harness, checkpoints, db)

    assert not {ext for ext in removed if ext.startswith("/acme/web/-/")}
    assert {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/web")} == WEB_CODE


async def test_an_entry_without_a_path_fails_the_walk(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points.pop(KEY)
    pathless = json.loads(json.dumps(EMPTY_TREE))
    pathless["data"]["project"]["repository"]["paginatedTree"]["nodes"][0]["blobs"]["nodes"] = [
        {"name": "x.md", "type": "blob", "sha": "s1", "webPath": "/acme/web/-/blob/HEAD/x.md", "webUrl": "u"},
    ]
    gitlab.fail("POST", r"^/api/graphql$", 200, body=pathless, body_contains='"acme/web"')

    await harness.sync_incomplete()

    assert {ext for ext in db.by_type("CODE_FILE") if ext.startswith("/acme/web")} == WEB_CODE
    assert checkpoints.code_checkpoint(WEB) is None


async def test_a_failed_read_of_the_stored_ids_fails_the_page(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    db.fail_lookup_for = {enc(blob("docs/User Guide.md"))}

    await harness.sync()

    assert stamp_of(checkpoints) is None
    assert enc(blob("docs/User Guide.md")) in db.records, "an incomplete walk removes nothing"
    assert checkpoints.points[KEY]["idSchemeEncoded"] is True


async def test_a_folder_link_encodes_its_path(harness, gitlab, db) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    folder = db.records[tree("my docs")]
    assert folder.mime_type == MimeTypes.FOLDER.value
    assert folder.weburl == f"{BASE_URL}/acme/web/-/tree/HEAD/my%20docs"


# ---------------------------------------------------------------- look-alike folders, failed moves, entry order

# "a%20b" is both the raw path of a folder literally named so and GitLab's encoding of "a b".
NESTED_LOOKALIKES = {"a b/x/y.md": "# ab\n", "a%20b/x/y.md": "# a20b\n"}


def live_code(db: FakeRecordsDb) -> dict[str, str]:
    return {ext: r.id for ext, r in db.records.items() if ext.startswith("/acme/web/-/") and not r.is_deleted}


def walk_in_order(monkeypatch: pytest.MonkeyPatch, arrange) -> None:
    real = fake._recursive_entries
    monkeypatch.setattr(fake, "_recursive_entries", lambda *a: arrange(list(real(*a))))


@pytest.mark.parametrize("order", ["sorted", "reversed", "shuffled"])
async def test_a_full_walk_keeps_look_alike_folders_apart(harness, gitlab, db, checkpoints, monkeypatch,
                                                          order) -> None:
    """Every record already raw: ``a b/x`` asks for the id ``a%20b/x`` as its old one, and finds the literal
    folder's live record there. It is not ``a b/x``'s, so nothing moves."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    before = live_code(db)
    shuffle = {"sorted": lambda e: e, "reversed": lambda e: e[::-1],
               "shuffled": lambda e: [e[i] for i in (3, 0, 5, 2, 1, 4) if i < len(e)] + e[6:]}[order]
    walk_in_order(monkeypatch, shuffle)
    gitlab.graphql_page_size = 1

    await full_sync(harness, checkpoints, db)

    assert live_code(db) == before
    assert not db.retired


async def test_a_look_alike_folder_walked_first_keeps_every_folder(harness, gitlab, db, checkpoints,
                                                                   monkeypatch) -> None:
    """Order a b, a%20b, a%20b/x, a b/x, one entry per page: the literal ``a%20b/x`` is met while ``a b/x``'s
    record still holds its new id."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    before = keys(db)
    as_old_build(db, checkpoints)
    rank = {"a b": 0, "a%20b": 1, "a%20b/x": 2, "a b/x": 3}
    walk_in_order(monkeypatch, lambda e: sorted(e, key=lambda n: rank.get(n["path"], -1 if n["type"] == "tree" else 9)))
    gitlab.graphql_page_size = 1

    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert keys(db) == before


async def test_a_failed_move_never_lets_another_folder_retire_its_record(harness, gitlab, db, checkpoints,
                                                                         monkeypatch) -> None:
    """Git's order, one entry per page; the store fails once on the move of ``a b/x``. The literal ``a%20b/x``
    then finds ``a b/x``'s record on its new id: it waits, the walk does not finish, and the next one does."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    before = keys(db)
    as_old_build(db, checkpoints)
    gitlab.graphql_page_size = 1
    real_move = db.on_records_moved
    failed: list[int] = []

    async def flaky(moves) -> None:
        if not failed and any(r.external_record_id == tree("a b/x") for _, r, _ in moves):
            failed.append(1)
            raise RuntimeError("graph write timed out")
        await real_move(moves)

    monkeypatch.setattr(db, "on_records_moved", flaky)

    await harness.sync()

    assert failed
    assert stamp_of(checkpoints) is None
    assert not db.retired and not db.deleted
    assert before[tree("a b/x")] in live_code(db).values()

    checkpoints.points[KEY]["idSchemeTriedAt"] -= DAY_MS
    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert keys(db) == before


async def test_a_move_that_fails_on_the_last_page_stamps_nothing_and_removes_nothing(harness, gitlab, db,
                                                                                     checkpoints, monkeypatch) -> None:
    await synced_with(harness, gitlab, {"docs/User Guide.md": "# g\n", "zz top.md": "# z\n"})
    as_old_build(db, checkpoints)
    gitlab.graphql_page_size = 1
    real_move = db.on_records_moved

    async def last_fails(moves) -> None:
        if any(r.external_record_id == blob("zz top.md") for _, r, _ in moves):
            raise RuntimeError("graph write timed out")
        await real_move(moves)

    monkeypatch.setattr(db, "on_records_moved", last_fails)
    await harness.sync()

    assert stamp_of(checkpoints) is None
    assert enc(blob("zz top.md")) in live_code(db)
    assert checkpoints.points[KEY].get("idSchemeEncoded") is True


async def test_runs_after_the_upgrade_walk_are_incremental(harness, gitlab, db, checkpoints, id_scans) -> None:
    await synced_with(harness, gitlab, {"docs/User Guide.md": "# g\n"})
    as_old_build(db, checkpoints)
    await harness.sync()
    walks, scans = web_walks(gitlab), len(id_scans)
    for i in range(2):
        gitlab.change_files(WEB, write={f"n{i}.md": "x\n", "docs/User Guide.md": f"# v{i}\n"})
        await harness.sync()
        assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert (web_walks(gitlab), len(id_scans)) == (walks, scans)
    assert copies(db, "docs/User Guide.md") == [blob("docs/User Guide.md")]


@pytest.mark.parametrize("order", ["sorted", "reversed", "blobs_first"])
async def test_a_deep_tree_split_over_pages_keeps_every_key(harness, gitlab, db, checkpoints, monkeypatch,
                                                            order) -> None:
    """Six nested folders with spaces and a file at each level, one entry per page."""
    deep = "s p/a c/d e/f g/h i/j k".split("/")
    files = {f"{'/'.join(deep[:i])}/f{i} #.md": f"# {i}\n" for i in range(1, 7)}
    await synced_with(harness, gitlab, files)
    before = keys(db)
    as_old_build(db, checkpoints)
    walk_in_order(monkeypatch, {"sorted": lambda e: e, "reversed": lambda e: e[::-1],
                                "blobs_first": lambda e: sorted(e, key=lambda n: n["type"] != "blob")}[order])
    gitlab.graphql_page_size = 1

    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert keys(db) == before
    for path in files:
        assert db.records[blob(path)].parent_external_record_id == tree(path.rpartition("/")[0])


async def test_ids_encoded_only_as_non_ascii_are_moved(harness, gitlab, db, checkpoints) -> None:
    await synced_with(harness, gitlab, {"日本語.md": "# ja\n"})
    before = keys(db)
    as_old_build(db, checkpoints)
    assert "%" in enc(blob("日本語.md")) and "%2" not in enc(blob("日本語.md"))

    await harness.sync()

    assert keys(db) == before
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_the_empty_tree_check_reads_the_walked_commit(harness, gitlab, db, checkpoints) -> None:
    build_acme(gitlab)
    await harness.sync()
    checkpoints.points.pop(KEY)
    gitlab.fail("POST", r"^/api/graphql$", 200, body=EMPTY_TREE, body_contains='"acme/web"')

    await harness.sync_incomplete()

    checks = gitlab.calls("GET", rf"^/api/v4/projects/{WEB}/repository/tree$")
    assert [r.params.get("ref") for r in checks] == [gitlab.projects[WEB].head.sha]


async def test_a_child_moved_after_its_parent_names_the_parent_s_new_id_first(harness, gitlab, db, checkpoints,
                                                                             monkeypatch) -> None:
    """The store finds a record's ancestors by id, and so its storage path: a child still naming its moved
    parent's old id would get an old path without that folder, and a blob move from there."""
    await synced_with(harness, gitlab, {"my docs/sub dir/c d.md": "# c\n"})
    as_old_build(db, checkpoints)
    gitlab.graphql_page_size = 1
    real_move = db.on_records_moved
    seen: list[tuple[str, str | None, str | None]] = []

    async def recording(moves) -> None:
        for old, rec, _ in moves:
            seen.append((rec.external_record_id, db.records[old].parent_external_record_id, rec.parent_external_record_id))
        await real_move(moves)

    monkeypatch.setattr(db, "on_records_moved", recording)
    await harness.sync()

    assert [ext for ext, _, _ in seen] == [tree("my docs"), tree("my docs/sub dir"), blob("my docs/sub dir/c d.md")]
    assert all(stored == new for _, stored, new in seen), seen


def recording_moves(db: FakeRecordsDb, monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, str | None]]]:
    """Each batch of moves: the new id and the parent id its stored record names when the batch starts."""
    real_move = db.on_records_moved
    batches: list[list[tuple[str, str | None]]] = []

    async def recording(moves) -> None:
        batches.append([(rec.external_record_id, db.records[old].parent_external_record_id) for old, rec, _ in moves])
        await real_move(moves)

    monkeypatch.setattr(db, "on_records_moved", recording)
    return batches


async def test_a_child_keeps_naming_its_parent_while_a_look_alike_holds_the_parent_s_new_id(
    harness, gitlab, db, checkpoints, monkeypatch,
) -> None:
    """The literal folder ``a%20b`` waits: ``a b``'s record still holds its new id. Its file moves meanwhile and
    must keep naming the literal folder's old id, where its parent still is, not ``a b``'s record."""
    await synced_with(harness, gitlab, {"a b/x.md": "# ab\n", "a%20b/y.md": "# a20b\n"})
    before = keys(db)
    as_old_build(db, checkpoints)
    rank = {"a%20b": 0, "a%20b/y.md": 1, "a b": 2, "a b/x.md": 3}
    walk_in_order(monkeypatch, lambda e: sorted(e, key=lambda n: rank.get(n["path"], -1)))
    gitlab.graphql_page_size = 1
    batches = recording_moves(db, monkeypatch)

    await harness.sync()

    stored_parent = dict(m for batch in batches for m in batch)[blob("a%20b/y.md")]
    assert stored_parent == enc(tree("a%20b"))
    assert keys(db) == before


async def test_parents_move_before_their_children_in_one_batch(harness, gitlab, db, checkpoints, monkeypatch) -> None:
    """The processor works out each record's new storage path as it moves it, from the parent at its new id."""
    await synced_with(harness, gitlab, {"my docs/sub dir/deep er/c.md": "# c\n"})
    as_old_build(db, checkpoints)
    walk_in_order(monkeypatch, lambda e: e[::-1])
    batches = recording_moves(db, monkeypatch)

    await harness.sync()

    folders = next(b for b in batches if len(b) > 1)
    assert [ext for ext, _ in folders] == [tree("my docs"), tree("my docs/sub dir"), tree("my docs/sub dir/deep er")]


# ---------------------------------------------------------------- folder links an older compare wrote


def with_unencoded_folder_links(db: FakeRecordsDb, *, tree_sha: bool = True) -> None:
    """Folder links as an older build's compare wrote them: the raw path, unencoded, so the literal folder
    ``a%20b/x``'s link reads as ``a b/x`` once decoded. Some of those builds stored the tree sha, later
    ones none."""
    for ext, r in db.records.items():
        if ext.startswith("/acme/web/-/tree/HEAD/"):
            r.weburl = BASE_URL + ext.replace("/-/tree/HEAD/", "/-/tree/main/", 1)
            if not tree_sha:
                r.external_revision_id = ""


def forget_id_check(checkpoints: FakeCheckpointStore) -> None:
    for field in ("idScheme", "idSchemeEncoded", "idSchemeTriedAt"):
        checkpoints.points[KEY].pop(field, None)


def parents_drawn(db: FakeRecordsDb) -> dict[str, tuple[set[str], set[str]]]:
    """Every live code record whose folder edge is not exactly the one from the record on its parent id."""
    wrong = {}
    for ext, r in db.records.items():
        if ext.startswith("/acme/web/-/") and not r.is_deleted:
            holder = db.records.get(r.parent_external_record_id or "")
            want = {holder.id} if holder is not None else set()
            if db.parent_keys(ext) != want:
                wrong[ext] = (db.parent_keys(ext), want)
    return wrong


@pytest.mark.parametrize("order", ["sorted", "reversed"])
@pytest.mark.parametrize("page", [1, 100])
async def test_older_unencoded_folder_links_keep_look_alikes_apart(harness, gitlab, db, checkpoints, monkeypatch,
                                                                   order, page) -> None:
    """Every id already raw, folder links unencoded: ``a b/x`` asks for ``a%20b/x`` as its old id and the
    literal folder's record there reads as either folder. The literal folder writes its walked link into it
    in place, so it stays the literal folder's: every record keeps its key and its folder edge."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    with_unencoded_folder_links(db)
    before = live_code(db)
    forget_id_check(checkpoints)
    walk_in_order(monkeypatch, lambda e: e[::-1] if order == "reversed" else e)
    gitlab.graphql_page_size = page

    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert tree("a%20b/x") in live_code(db), "the literal folder a%20b/x lost its record"
    assert live_code(db) == before
    assert not parents_drawn(db)


@pytest.mark.parametrize("page", [1, 100])
async def test_a_new_folder_never_takes_the_record_an_older_compare_wrote_for_its_look_alike(
    harness, gitlab, db, checkpoints, monkeypatch, page,
) -> None:
    """A compare stores a folder at its raw id without a tree sha: its id names it, whatever its link says.
    ``a b/x`` is new to the store; the literal folder's record on ``a%20b/x`` stays the literal folder's.
    The exact scan reads every id here as raw (a literal ``%`` rebuilds to itself), so the id walk is forced."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    for path in ("a b/x/y.md", "a b/x", "a b"):
        del db.records[blob(path) if path.endswith(".md") else tree(path)]
    with_unencoded_folder_links(db, tree_sha=False)
    before = live_code(db)
    forget_id_check(checkpoints)
    async def flagged(self, project_id: int) -> bool:
        return True
    monkeypatch.setattr(ReposSync, "_stored_code_has_encoded_ids", flagged)
    gitlab.graphql_page_size = page

    await harness.sync()

    now = live_code(db)
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert {e: k for e, k in now.items() if e in before} == before
    assert {tree("a b"), tree("a b/x"), blob("a b/x/y.md")} <= set(now)
    assert not parents_drawn(db)


async def test_a_deleted_look_alike_s_older_compare_record_costs_at_most_one_key(harness, gitlab, db,
                                                                                checkpoints) -> None:
    """Known limit. The literal ``a%20b/x`` is gone from git, but the walk was never told (the checkpoint
    moved past the delete). Its record from an older compare (raw id, unencoded link, tree sha) reads
    exactly as ``a b/x``'s record from an older walk would, so ``a b/x`` may take its key. No live entry
    loses its record, and every folder edge is right."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    with_unencoded_folder_links(db)
    before = live_code(db)
    checkpoints.points[KEY]["last_commit_sha"] = gitlab.change_files(WEB, delete=("a%20b/x/y.md",))
    forget_id_check(checkpoints)

    await harness.sync()

    now = live_code(db)
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert now[blob("a b/x/y.md")] == before[blob("a b/x/y.md")]
    assert now[tree("a b")] == before[tree("a b")]
    assert now[tree("a b/x")] in (before[tree("a b/x")], before[tree("a%20b/x")])
    assert not parents_drawn(db)


FOLDER_LINK_SHAPES = {
    "missing": None,
    "malformed": "not a link",
    "blob_kind": f"{BASE_URL}/acme/web/-/blob/main/a%20b/x",
    "double_encoded": f"{BASE_URL}/acme/web/-/tree/main/a%2520b/x",
    "query": f"{BASE_URL}/acme/web/-/tree/main/a%20b/x?ref_type=heads",
    "branch_with_slash": f"{BASE_URL}/acme/web/-/tree/feature/a%20b/a%20b/x",
    "at_sha": f"{BASE_URL}/acme/web/-/tree/{'f' * 40}/a%20b/x",
}


@pytest.mark.parametrize("shape", sorted(FOLDER_LINK_SHAPES))
async def test_an_unusual_folder_link_never_merges_look_alikes(harness, gitlab, db, checkpoints, shape) -> None:
    """Whatever the stored link of the encoded ``a b/x`` next to the literal ``a%20b/x``, no record is lost and
    the literal folder keeps its key. A link that names no folder cannot hand ``a b/x`` its record: the
    literal folder's move then waits for that record's id and the walk does not finish (no build stored such
    links)."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    before = keys(db)
    as_old_build(db, checkpoints)
    db.records[enc(tree("a b/x"))].weburl = FOLDER_LINK_SHAPES[shape]

    await harness.sync()

    now = live_code(db)
    for path in ("a b/x", "a%20b/x"):
        assert tree(path) in now or enc(tree(path)) in now, f"{path} lost its record"
    assert set(before.values()) <= set(now.values()) | {before[tree("a b/x")]}
    assert now.get(tree("a b/x")) != before[tree("a%20b/x")]
    readable = shape in ("double_encoded", "branch_with_slash", "at_sha")
    assert (stamp_of(checkpoints) == valid_stamp(gitlab)) == readable
    if readable:
        assert set(now) == set(before)


async def test_a_page_whose_read_failed_still_claims_its_old_ids(harness, gitlab, db, checkpoints,
                                                                 monkeypatch) -> None:
    """The store read of the page holding ``a b/x`` fails once, so it is not moved. The literal ``a%20b/x`` then
    finds ``a b/x``'s record on its new id and waits: that record is kept (a walked entry asked for its id),
    the walk does not finish, and the next one does."""
    await synced_with(harness, gitlab, NESTED_LOOKALIKES)
    before = keys(db)
    as_old_build(db, checkpoints)
    gitlab.graphql_page_size = 1
    real = db.get_records_by_external_ids
    fired: list[int] = []

    async def once(connector_id: str, ids: list[str]) -> dict:
        if not fired and enc(tree("a b/x")) in ids:
            fired.append(1)
            raise RuntimeError("graph read timed out")
        return await real(connector_id, ids)

    monkeypatch.setattr(db, "get_records_by_external_ids", once)
    await harness.sync()

    assert fired
    assert before[tree("a b/x")] in live_code(db).values(), "a b/x's record went while its own walk could not move it"
    assert stamp_of(checkpoints) is None

    checkpoints.points[KEY]["idSchemeTriedAt"] = 0
    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert keys(db) == before


# ---------------------------------------------------------------- folder edges while a look-alike holds an id


@pytest.mark.parametrize("order", ["sorted", "reversed", "shuffled"])
@pytest.mark.parametrize("page", [1, 3, 100])
async def test_a_file_waits_while_a_look_alike_holds_its_folder_s_id(harness, gitlab, db, checkpoints,
                                                                    monkeypatch, order, page) -> None:
    """In an older build's store ``é/x`` sits on ``%C3%A9/x``, the raw id of the folder literally named so, whose
    move waits until ``é/x`` has left. Its file ``y.md`` must not be hung under ``é/x``'s record meanwhile (git's
    own order meets ``%`` before ``é``): it is written once its folder holds its id."""
    await synced_with(harness, gitlab, {"é/x/z.md": "# z\n", "%C3%A9/x/y.md": "# y\n"})
    before = keys(db)
    as_old_build(db, checkpoints)
    walk_in_order(monkeypatch, {"sorted": lambda e: e, "reversed": lambda e: e[::-1],
                                "shuffled": lambda e: [e[i] for i in (5, 2, 7, 0, 3, 6, 1, 4) if i < len(e)] + e[8:]}[order])
    gitlab.graphql_page_size = page

    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert keys(db) == before
    assert not parents_drawn(db)
    assert db.parent_keys(blob("%C3%A9/x/y.md")) == {before[tree("%C3%A9/x")]}


async def test_a_moved_child_names_its_parent_by_identity_not_by_whoever_holds_the_old_id(
    harness, gitlab, db, checkpoints, monkeypatch,
) -> None:
    """The page holding ``a b/x/y.md`` cannot read the store, so it is not moved, while the literal ``a%20b/x``
    moves onto ``a%20b/x``, the id y.md's record still names as its parent. On the next walk y.md must be
    pointed at ``a b/x`` before it moves: through the record on its old parent id the store would build its old
    storage path from another folder."""
    await synced_with(harness, gitlab, {**NESTED_LOOKALIKES, "y.md": "# root\n"})
    before = keys(db)
    as_old_build(db, checkpoints)
    gitlab.graphql_page_size = 1
    child = blob("a b/x/y.md")
    real = db.get_records_by_external_ids
    fired: list[int] = []

    async def once(connector_id: str, ids: list[str]) -> dict:
        if not fired and enc(child) in ids:
            fired.append(1)
            raise RuntimeError("graph read timed out")
        return await real(connector_id, ids)

    monkeypatch.setattr(db, "get_records_by_external_ids", once)
    await harness.sync()
    monkeypatch.setattr(db, "get_records_by_external_ids", real)
    assert fired and db.records[enc(child)].parent_external_record_id == tree("a%20b/x")
    batches = recording_moves(db, monkeypatch)

    checkpoints.points[KEY]["idSchemeTriedAt"] = 0
    await harness.sync()

    assert dict(m for batch in batches for m in batch)[child] == tree("a b/x")
    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert keys(db) == before
    assert not parents_drawn(db)


async def test_the_stored_paths_of_a_page_s_files_are_read_in_one_call(harness, gitlab, db, checkpoints,
                                                                     monkeypatch) -> None:
    await synced_with(harness, gitlab, SPECIAL)
    as_old_build(db, checkpoints)
    reads: list[list[str]] = []
    real = db.get_typed_records_by_ids

    async def recording(record_ids: list[str], **kw: object) -> dict:
        reads.append(list(record_ids))
        return await real(record_ids, **kw)

    async def single(*_: object, **__: object) -> None:
        raise AssertionError("one read per moved file")

    monkeypatch.setattr(db, "get_typed_records_by_ids", recording)
    monkeypatch.setattr(db, "get_typed_record_by_external_id", single)
    await harness.sync()

    assert len(reads) == 1 and len(reads[0]) == len(SPECIAL)
    assert stamp_of(checkpoints) == valid_stamp(gitlab)


async def test_a_new_folder_in_a_folder_moved_in_the_same_page_hangs_under_that_folder(harness, gitlab, db,
                                                                                      checkpoints) -> None:
    """Plain writes of a page go before its moves: a folder added since the last sync waits for its parent's move
    rather than being written under an id nothing holds yet."""
    await synced_with(harness, gitlab, {"my docs/a#b.md": "# ab\n"})
    before = keys(db)
    as_old_build(db, checkpoints)
    gitlab.change_files(WEB, write={"my docs/new dir/f.md": "# new\n"})

    await harness.sync()

    assert stamp_of(checkpoints) == valid_stamp(gitlab)
    assert {e: k for e, k in keys(db).items() if e in before} == before
    assert db.parent_keys(tree("my docs/new dir")) == {before[tree("my docs")]}
    assert not parents_drawn(db)
