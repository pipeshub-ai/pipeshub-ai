"""CG34 slice 1: classifying a branch's changed paths, the stored diff format, and the branch diff store."""
import gzip
import json

import pytest

from app.modules.code_graph import branch_diff as bd
from app.modules.code_graph.branch_diff import (
    BranchDiff,
    BranchDiffFormatError,
    ChangeStatus,
    DiffFile,
    DiffHeader,
    LiveFile,
    PathChange,
    TooDivergent,
    branch_record_id,
    classify_changes,
    decode,
    encode,
    merged_edges,
    versions_match,
)
from app.modules.code_graph.branch_store import (
    BranchDiffStore,
    BranchDiffStoreError,
    PointerMoved,
    document_path,
    pointer_key,
)
from app.modules.code_graph.version import EDGE_RULES_VERSION, parser_version_for

from .sync_point_fakes import FakeSyncPoints

A, M, D, R = ChangeStatus.ADDED, ChangeStatus.MODIFIED, ChangeStatus.DELETED, ChangeStatus.RENAMED


def classify(changes, live) -> bd.Classified:
    return classify_changes(changes, live, record_group_id="g", branch="b")


def test_a_modified_file_keeps_its_live_record_and_a_new_one_gets_a_branch_id() -> None:
    out = classify([PathChange(M, "a.py", sha="2"), PathChange(A, "n.py", sha="9")], {"a.py": LiveFile("rec-a", "1")})
    assert out.files == [DiffFile("a.py", "rec-a", new=False), DiffFile("n.py", branch_record_id("g", "b", "n.py"), new=True)]
    assert branch_record_id("g", "b", "n.py").startswith("br-") and branch_record_id("g", "b", "n.py") != branch_record_id("g", "c", "n.py")


def test_paths_are_judged_by_the_current_base_not_by_the_compare_status() -> None:
    live = {"both.py": LiveFile("rec-both", "1")}
    out = classify([
        PathChange(M, "trashed.py", sha="2"),       # modified since the merge-base, but the base trashed it: new
        PathChange(A, "both.py", sha="3"),          # added on both sides: the base's record
        PathChange(D, "gone.py"),                   # deleted on the branch, and already gone from the base: nothing
    ], live)
    assert [(f.path, f.record_id, f.new) for f in out.files] == [
        ("trashed.py", branch_record_id("g", "b", "trashed.py"), True), ("both.py", "rec-both", False)]
    assert out.deleted == {}


def test_a_file_identical_to_the_base_is_skipped_and_a_delete_of_a_live_file_is_kept() -> None:
    out = classify([PathChange(M, "same.py", sha="1"), PathChange(D, "old.py")],
                   {"same.py": LiveFile("rec-s", "1"), "old.py": LiveFile("rec-o")})
    assert out.files == [] and out.skipped == ["same.py"] and out.deleted == {"old.py": "rec-o"}


def test_a_rename_keeps_the_old_paths_record_unless_the_base_has_the_new_path() -> None:
    moved = classify([PathChange(R, "new.py", old_path="old.py", sha="2")], {"old.py": LiveFile("rec-o", "1")})
    assert moved.files == [DiffFile("new.py", "rec-o", new=False)] and moved.deleted == {}
    collided = classify([PathChange(R, "new.py", old_path="old.py", sha="2")],
                        {"old.py": LiveFile("rec-o", "1"), "new.py": LiveFile("rec-n", "3")})
    assert collided.files == [DiffFile("new.py", "rec-n", new=False)] and collided.deleted == {"old.py": "rec-o"}


def test_a_path_listed_twice_is_refused() -> None:
    with pytest.raises(ValueError):
        classify([PathChange(M, "a.py"), PathChange(D, "a.py")], {})


def _header(**kw) -> DiffHeader:
    return DiffHeader(**{"org_id": "o", "connector_id": "c", "record_group_id": "g", "branch": "b", "branch_head": "h",
                         "merge_base": "m", "base_commit": "x", "base_generation": 3, **kw})


def _diff(**kw) -> BranchDiff:
    return BranchDiff(header=_header(), **kw)


def test_the_format_round_trips_every_part() -> None:
    diff = _diff(files=[DiffFile("a.py", "rec-a", new=False, also_changed_on_base=True)],
                 rows={"blocks": [{"_key": "k", "recordId": "rec-a"}]}, parsed={"rec-a": {"block_containers": {}}},
                 deleted_records=["rec-d"], block_tombstones=["t"], edges=[{"_from": "blocks/k", "_to": "x", "relationshipType": "CALLS"}],
                 edge_adds=[{"_from": "u", "_to": "v", "relationshipType": "CALLS"}], edge_tombstones=[("u", "w", "CALLS")],
                 block_overrides=[{"_key": "o", "externalRefs": ["r"]}])
    data = encode(diff)
    assert data == encode(diff), "deterministic bytes"
    assert decode(data) == diff


@pytest.mark.parametrize("data", [
    b"not gzip",
    gzip.compress(b"not json"),
    gzip.compress(json.dumps({"formatVersion": 999}).encode()),
    gzip.compress(json.dumps({"formatVersion": bd.FORMAT_VERSION, "header": {}}).encode()),
])
def test_an_unreadable_document_raises_a_format_error(data: bytes) -> None:
    with pytest.raises(BranchDiffFormatError):
        decode(data)


def test_caps_make_a_branch_too_divergent(monkeypatch: pytest.MonkeyPatch) -> None:
    many = [DiffFile(f"{i}.py", f"r{i}", new=True) for i in range(bd.MAX_CHANGED_FILES + 1)]
    with pytest.raises(TooDivergent):
        encode(_diff(files=many))
    monkeypatch.setattr(bd, "MAX_ARTIFACT_BYTES", 10)
    with pytest.raises(TooDivergent):
        encode(_diff())
    with pytest.raises(BranchDiffFormatError):
        decode(b"x" * 11)


def test_a_document_that_inflates_past_the_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bd, "_MAX_INFLATED_BYTES", 100)
    with pytest.raises(BranchDiffFormatError):
        decode(encode(_diff(parsed={"r": {"t": "x" * 200}})))


def test_versions_match_only_the_running_rules_and_parsers() -> None:
    assert versions_match(_header(parser_versions={"java": parser_version_for("java"), "python": parser_version_for("python")}))
    assert not versions_match(_header(edge_rules_version=EDGE_RULES_VERSION + "-old"))
    assert not versions_match(_header(parser_versions={"java": "2000.1.1"}))


def test_merge_voids_changed_sources_hidden_targets_and_tombstones() -> None:
    owner = {"kc": "rec-c", "kd": "rec-d", "ku": "rec-u", "kt": "rec-c", "kv": "rec-u"}
    base = [
        {"_from": "blocks/kc", "_to": "blocks/ku", "relationshipType": "CALLS"},      # source changed: void
        {"_from": "records/rec-c", "_to": "blocks/kc", "relationshipType": "CONTAINS"},  # record-sourced: void
        {"_from": "blocks/ku", "_to": "blocks/kd", "relationshipType": "CALLS"},      # into a deleted file
        {"_from": "blocks/ku", "_to": "blocks/kt", "relationshipType": "CALLS"},      # into a tombstoned block
        {"_from": "blocks/ku", "_to": "blocks/kv", "relationshipType": "CALLS"},      # tombstoned edge
        {"_from": "blocks/kv", "_to": "blocks/kc", "relationshipType": "CALLS"},      # kept: block key survives
    ]
    diff = _diff(files=[DiffFile("c.py", "rec-c", new=False)], deleted_records=["rec-d"], block_tombstones=["kt"],
                 edges=[{"_from": "records/rec-c", "_to": "blocks/kc", "relationshipType": "CONTAINS", "new": 1}],
                 edge_adds=[{"_from": "blocks/ku", "_to": "blocks/kc", "relationshipType": "CALLS"}],
                 edge_tombstones=[("blocks/ku", "blocks/kv", "CALLS")])
    got = {(e["_from"], e["_to"]) for e in merged_edges(base, diff, owner.get)}
    assert got == {("blocks/kv", "blocks/kc"), ("records/rec-c", "blocks/kc"), ("blocks/ku", "blocks/kc")}


def test_the_edge_delta_keeps_a_kept_edge_whose_meaning_changed() -> None:
    before = [{"_from": "blocks/u", "_to": "blocks/v", "relationshipType": "CALLS", "resolution": "name", "buildGeneration": 1}]
    after = [{"_from": "blocks/u", "_to": "blocks/v", "relationshipType": "CALLS", "resolution": "import", "buildGeneration": 2}]
    same = [{**before[0], "buildGeneration": 2}]
    blocks = [{"_key": "u", "recordId": "rec-u"}, {"_key": "v", "recordId": "rec-v"}]
    changed = bd.diff_from_rows(_header(), [], {}, before_blocks=blocks, after_blocks=blocks, before_edges=before, after_edges=after)
    assert changed.edge_tombstones == [("blocks/u", "blocks/v", "CALLS")] and changed.edge_adds == after
    rebuilt = bd.diff_from_rows(_header(), [], {}, before_blocks=blocks, after_blocks=blocks, before_edges=before, after_edges=same)
    assert rebuilt.edge_tombstones == [] and rebuilt.edge_adds == [], "a new build generation alone is no change"


class FakeBlobs:
    def __init__(self) -> None:
        self.docs: dict[str, bytes] = {}
        self.paths: dict[str, str] = {}
        self.fail_save = False
        self.fail_purge = False
        self.n = 0

    async def save_binary_to_storage(self, org_id, record_id, file_name, extension, content_type, binary_data, *, document_path=None) -> tuple[str | None, int | None]:
        if self.fail_save:
            return None, None
        self.n += 1
        doc = f"{org_id}-doc{self.n}"
        self.docs[doc], self.paths[doc] = binary_data, document_path
        return doc, len(binary_data)

    async def read_binary_from_storage(self, org_id, document_id, *, version=None, max_bytes=None) -> bytes:
        return self.docs[document_id]

    async def purge_document(self, org_id, document_id) -> int:
        if self.fail_purge:
            raise ConnectionError("storage down")
        return int(self.docs.pop(document_id, None) is not None)


@pytest.fixture
def store() -> tuple[BranchDiffStore, FakeSyncPoints, "FakeBlobs"]:
    graph, blobs = FakeSyncPoints(), FakeBlobs()
    return BranchDiffStore(graph, blobs), graph, blobs


async def test_publish_points_the_branch_at_the_new_document_and_purges_the_old(store) -> None:
    diffs, graph, blobs = store
    assert await diffs.load("o", "g", "b") is None
    first = await diffs.publish(_diff(), expected_document_id=None)
    assert blobs.paths[first] == document_path("g", "b")
    point = graph.points[pointer_key("g", "b")]
    assert (point["documentId"], point["orgId"], point["branch"], point["keepOnFullSync"]) == (first, "o", "b", True)
    second = await diffs.publish(_diff(edges=[{"_from": "a", "_to": "b", "relationshipType": "CALLS"}]), expected_document_id=first)
    assert first not in blobs.docs and (await diffs.load("o", "g", "b")).edges[0]["_to"] == "b"
    assert graph.points[pointer_key("g", "b")]["documentId"] == second


async def test_a_build_that_lost_the_pointer_purges_its_own_document(store) -> None:
    diffs, graph, blobs = store
    winner = await diffs.publish(_diff(), expected_document_id=None)
    with pytest.raises(PointerMoved):
        await diffs.publish(_diff(), expected_document_id="stale")
    with pytest.raises(PointerMoved):
        await diffs.publish(_diff(), expected_document_id=None)
    assert set(blobs.docs) == {winner} and graph.points[pointer_key("g", "b")]["documentId"] == winner


async def test_a_document_storage_did_not_keep_is_never_pointed_at(store) -> None:
    diffs, graph, blobs = store
    blobs.fail_save = True
    with pytest.raises(BranchDiffStoreError):
        await diffs.publish(_diff(), expected_document_id=None)
    assert graph.points == {}


async def test_a_failed_purge_of_the_old_document_leaves_the_new_pointer(store) -> None:
    diffs, graph, blobs = store
    first = await diffs.publish(_diff(), expected_document_id=None)
    blobs.fail_purge = True
    second = await diffs.publish(_diff(), expected_document_id=first)
    assert graph.points[pointer_key("g", "b")]["documentId"] == second


async def test_load_refuses_a_pointer_or_document_of_another_org_or_branch(store) -> None:
    diffs, graph, blobs = store
    doc = await diffs.publish(_diff(), expected_document_id=None)
    with pytest.raises(BranchDiffFormatError):
        await diffs.load("other-org", "g", "b")
    graph.points[pointer_key("g", "b")]["branch"] = "renamed"
    with pytest.raises(BranchDiffStoreError):
        await diffs.load("o", "g", "b")
    graph.points[pointer_key("g", "b")]["branch"] = "b"
    blobs.docs[doc] = encode(BranchDiff(header=_header(branch="other")))
    with pytest.raises(BranchDiffFormatError):
        await diffs.load("o", "g", "b")


async def test_remove_stops_serving_first_and_a_failed_purge_is_finished_later(store) -> None:
    diffs, graph, blobs = store
    doc = await diffs.publish(_diff(), expected_document_id=None)
    blobs.fail_purge = True
    with pytest.raises(ConnectionError):
        await diffs.remove("o", "g", "b")
    assert await diffs.load("o", "g", "b") is None, "not served once removal began"
    blobs.fail_purge = False
    await diffs.remove("o", "g", "b")
    assert doc not in blobs.docs and graph.points == {}
