"""The Local Repository connector on a pushed mirror, against the in-memory graph of the Folder connector tests."""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import hashlib
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import file_types
from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.filters import Filter, FilterType, MultiselectOperator
from app.connectors.core.sync.first_sync_watch import check_first_syncs
from app.connectors.sources.local_folder import connector as folder_mod
from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import store
from app.connectors.sources.local_repo.connector import LocalRepoConnector
from app.models.entities import CodeFileRecord, RecordType
from app.models.permission import PermissionType
from tests.unit.connectors.sources.local_folder.harness import (
    FakeSyncPoint,
    FilterCollection,
    Graph,
    User,
    full_sync_unlinks,
    mod,
)

KEY = "repo-key-0001"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def push_uncommitted(repo: store.Repo, **files: str) -> None:
    repo.store([{"path": p, "sha256": sha(t), "content": t} for p, t in files.items()])


def push(repo: store.Repo, **files: str) -> None:
    push_uncommitted(repo, **files)
    repo.commit()  # the sync indexes what a commit published


def connector(user_id: str = "u1", key: str = KEY, extra_sync: dict | None = None):
    graph = Graph()
    graph.org_id = "org-1"
    user = MagicMock(spec=User)
    user.id, user.org_id, user.email, user.full_name, user.is_active = user_id, "org-1", f"{user_id}@example.com", user_id, True
    graph.get_user_by_user_id = AsyncMock(return_value=user)
    graph.on_new_app_users = AsyncMock()
    cfg = MagicMock()
    cfg.get_config = AsyncMock(side_effect=lambda path: {"sync": {"customValues": {"repo_key": key}, **(extra_sync or {})}})
    c = LocalRepoConnector(MagicMock(), graph, MagicMock(), cfg, f"conn-{user_id}", "personal", user_id)
    c.record_sync_point = FakeSyncPoint()
    return c, graph


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    repo = store.Repo("org-1", "u1", KEY)
    repo.save_meta(name="shop")
    patcher = patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection())))
    patcher.start()
    c, graph = connector()
    yield type("Env", (), {"repo": repo, "c": c, "graph": graph, "base": tmp_path})
    patcher.stop()


async def test_a_pushed_repo_becomes_one_named_repository_owned_by_the_pusher(env):
    push(env.repo, **{"src/app.py": "def run():\n    return 1\n", "README.md": "# shop\n"})
    await env.c.run_sync()
    recs = env.graph.records
    assert sorted(recs) == ["README.md", "src", "src/app.py"]
    code = recs["src/app.py"]
    assert isinstance(code, CodeFileRecord) and code.language == "python" and code.connector_name == Connectors.LOCAL_REPO
    groups = {g.external_group_id: g for g in env.graph.groups}
    repo_group = groups["folder:conn-u1:.-code-repository"]  # the suffix the code tools list repositories by
    assert repo_group.name == "shop" and code.external_record_group_id == repo_group.external_group_id
    assert {p.email: p.type for p in env.graph.perms} == {"u1@example.com": PermissionType.OWNER}
    # nothing about the server's disk leaks into what is stored
    assert str(env.base) not in " ".join(str(r.weburl) for r in recs.values()) + " ".join(str(g.web_url) for g in env.graph.groups)
    # nor the client's repository key, which a search result would otherwise carry in the file's address
    assert env.repo.key not in " ".join(str(r.weburl) for r in recs.values()) + " ".join(str(g.web_url) for g in env.graph.groups)


@pytest.mark.parametrize("snapshots", ["0", "1"])
@pytest.mark.parametrize("files", [{"a.py": "x = 1\n"}, {".env": "TOKEN=1\n"}], ids=["indexed", "all left out"])
async def test_only_a_sync_before_the_first_push_says_nothing_was_sent_yet(env, monkeypatch, snapshots, files):
    """Files that were pushed and all left out count as sent, so the first sync ends with a notice."""
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", snapshots)
    await env.c.run_sync()
    assert env.c.last_sync_summary == {"nothingSentYet": True}

    env.c.last_sync_summary = None  # as the runner does before each run
    push(env.repo, **files)
    await env.c.run_sync()
    assert env.c.last_sync_summary is None


async def test_a_commit_between_the_pin_and_the_lease_counts_as_sent(env, monkeypatch):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1")
    take = env.c._take_lease

    async def commit_first():
        push(env.repo, **{"a.py": "x = 1\n"})
        await take()

    monkeypatch.setattr(env.c, "_take_lease", commit_first)
    await env.c.run_sync()
    assert env.c.last_sync_summary is None


async def test_a_push_right_after_registration_is_announced_once_and_only_when_it_is_indexed(env):
    """The readiness check falls between the empty sync that registration starts and the sync of the push."""
    app = {"_key": "c1", "name": "shop", "isActive": True, "status": "IDLE", "createdBy": "u1", "awaitingFirstSync": True}
    counts: dict[str, int] = {}

    async def update(_id, _collection, fields, expected):
        if any(app.get(k) != v for k, v in expected.items()):
            return False
        app.update(fields)
        return True

    gp, notices = AsyncMock(), AsyncMock()
    gp.get_all_orgs.return_value = [{"_key": "org-1"}]
    gp.get_org_apps.side_effect = lambda _org: [dict(app)]
    gp.count_connector_records_by_status.side_effect = lambda _id, statuses: {k: v for k, v in counts.items() if k in statuses}
    gp.update_node_fields_if_match.side_effect = update

    async def sync():  # as the runner does around a run
        env.c.last_sync_summary = None
        await env.c.run_sync()
        app.update(lastSyncOutcome="succeeded", lastSyncSummary=json.dumps(env.c.last_sync_summary))

    async def check():
        return await check_first_syncs(gp, notices, logging.getLogger("test"))

    await sync()
    push(env.repo, **{"a.py": "x = 1\n"})
    assert await check() == []
    assert app["awaitingFirstSync"] is True and not app.get("readyAtTimestamp")

    await sync()
    counts["QUEUED"] = 1
    assert await check() == []
    counts.clear()
    counts["COMPLETED"] = 1
    assert await check() == ["c1"] and await check() == []
    notices.publish_notification.assert_awaited_once()
    assert notices.publish_notification.await_args.kwargs["message"] == "1 items from shop are now searchable."


async def test_a_second_user_with_the_same_key_gets_an_empty_repository_and_cannot_reach_the_first(env):
    push(env.repo, **{"secret.py": "TOKEN = 1\n"})
    other, graph2 = connector("u2")  # same key, other owner: a different directory, which does not exist
    with pytest.raises(ValueError, match="nothing has been pushed"):
        await other.run_sync()
    assert graph2.records == {}
    mine = store.Repo("org-1", "u2", KEY)
    mine.save_meta(name="mine")
    push(mine, **{"own.py": "x = 1\n"})
    await other.run_sync()
    assert sorted(graph2.records) == ["own.py"]  # only its own files, never secret.py


async def test_a_root_or_key_in_the_config_cannot_point_at_another_directory(env):
    push(env.repo, **{"a.py": "a = 1\n"})
    c, graph = connector(extra_sync={"root": "/etc"})
    await c.run_sync()
    assert sorted(graph.records) == ["a.py"] and c.root == env.repo.current_tree() and c.root.parent == (store.repo_dir("org-1", "u1", KEY) / "generations").resolve()
    traversal, _ = connector(key="../../u2/anything-0001")
    with pytest.raises(ValueError):
        await traversal.run_sync()


async def test_unchanged_files_are_not_written_again_and_a_change_writes_one_record(env):
    push(env.repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    await env.c.run_sync()
    env.graph.new_calls.clear()
    await env.c.run_sync()
    assert env.graph.new_calls == []
    push(env.repo, **{"a.py": "a = 2\n"})
    await env.c.run_sync()
    assert env.graph.new_calls == [["a.py"]]


async def test_a_deleted_file_loses_its_record_and_a_rename_leaves_nothing_under_the_old_name(env):
    push(env.repo, **{"old/name.py": "def f():\n    return 1\n", "keep.py": "k = 1\n"})
    await env.c.run_sync()
    env.repo.diff([], False, ["old/name.py"])
    push(env.repo, **{"new/name.py": "def f():\n    return 1\n"})
    await env.c.run_sync()
    assert sorted(env.graph.records) == ["keep.py", "new", "new/name.py"]
    assert "old/name.py" in env.graph.deleted and "old" in env.graph.deleted


async def test_a_gitignore_that_was_pushed_does_not_leave_out_what_the_client_sent(env):
    # The client sends what git tracks (git keeps tracking a file a pattern matches), and the push and the commit counted it: the sync gives it a record too.
    push(env.repo, **{".gitignore": "secrets/\n*.local\n", "secrets/key.py": "K = 1\n", "a.local": "x\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert sorted(env.graph.records) == [".gitignore", "a.local", "app.py", "secrets", "secrets/key.py"]


async def test_a_sync_that_ends_after_its_repository_was_removed_does_not_make_it_again(env):
    push(env.repo, **{"a.py": "a = 1\n"})
    await env.c.run_sync()
    env.repo.destroy()
    await env.c._sync_finished({}, set())
    assert not env.repo.dir.exists()  # no ghost directory for the next sync to walk (and unlink every record of)


def test_a_removed_repository_is_refused_with_the_one_message(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    c, _ = connector()
    cfg = {"customValues": {"repo_key": KEY}}
    with pytest.raises(scan.PathRefused, match="or it was removed"):
        c._resolve_root(cfg)  # never created
    repo = store.Repo("org-1", "u1", KEY)
    repo.save_meta(name="x")
    push(repo, **{"a.py": "a = 1\n"})
    repo.destroy()
    with pytest.raises(scan.PathRefused, match="or it was removed"):
        c._resolve_root(cfg)


async def test_a_file_that_becomes_generated_and_whose_record_cannot_be_removed_is_not_reported_excluded_yet(env):
    """The content changes and the rules do not, so the record is retired through the sync's own delete (the retry guard), not the prune."""
    push(env.repo, **{"a.py": "x = 1\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert "a.py" in env.graph.records
    push(env.repo, **{"a.py": "# Code generated by protoc-gen-go. DO NOT EDIT.\nx = 1\n"})
    with patch.object(env.c, "_delete", AsyncMock(side_effect=lambda ids: list(ids))):  # every delete fails: retried next sync
        await env.c.run_sync()
    assert "a.py" in env.graph.records and "a.py" not in env.repo.meta().get("excludedFiles", {})
    await env.c.run_sync()  # the retry removes the record: now it is reported
    assert "a.py" not in env.graph.records and env.repo.meta()["excludedFiles"] == {"a.py": "generated"}


async def test_a_marked_file_whose_record_the_prune_cannot_remove_after_new_rules_is_not_reported_excluded_yet(env):
    push(env.repo, **{"a.local": "x = 1\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    # New linguist rules reset the file list, so only the prune of unseen records can retire a.local's record.
    push(env.repo, **{".gitattributes": "*.local linguist-generated\n"})
    with patch.object(env.c, "_delete", AsyncMock(side_effect=lambda ids: list(ids))):  # every delete fails: retried next sync
        await env.c.run_sync()
    assert "a.local" in env.graph.records and "a.local" not in env.repo.meta().get("excludedFiles", {})
    await env.c.run_sync()
    assert "a.local" not in env.graph.records and env.repo.meta()["excludedFiles"] == {"a.local": "gitattributes"}



def test_the_root_resolution_refuses_a_missing_mirror(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    c, _ = connector()
    with pytest.raises(scan.PathRefused):
        c._resolve_root({"customValues": {"repo_key": KEY}})


async def test_the_factory_builds_the_local_repository_connector_not_a_folder_one(env):
    from app.connectors.core.factory.connector_factory import ConnectorFactory
    from app.connectors.sources.local_folder.connector import FolderConnector

    assert ConnectorFactory.get_connector_class("Local Repository".replace(" ", "")) is LocalRepoConnector
    built = await LocalRepoConnector.create_connector(MagicMock(), MagicMock(), MagicMock(), "c9", "personal", "u1", data_entities_processor=env.graph)
    assert type(built) is LocalRepoConnector
    folder = await FolderConnector.create_connector(MagicMock(), MagicMock(), MagicMock(), "c8", "personal", "u1", data_entities_processor=env.graph)
    assert type(folder) is FolderConnector


async def test_images_and_svg_are_not_sent_to_the_indexer_because_they_need_a_vision_model(env):
    # With no model set up (a fresh standalone) an image fails its record and so used to fail the whole repository.
    push(env.repo, **{"logo.svg": "<svg xmlns='http://www.w3.org/2000/svg'><rect width='1' height='1'/></svg>\n", "a.py": "x = 1\n", "page.html": "<h1>hi</h1>\n"})
    await env.c.run_sync()
    recs = env.graph.records
    assert recs["logo.svg"].indexing_status == "AUTO_INDEX_OFF"
    assert recs["a.py"].indexing_status == "QUEUED" and recs["page.html"].indexing_status == "QUEUED"


async def test_the_sync_keeps_source_folders_named_like_build_output_and_still_drops_dependency_folders(env):
    push(env.repo, **{"internal/build/gen.go": "package build\n", "lib/env/loader.py": "x = 1\n", "node_modules/x/index.js": "x\n"})
    # the server refuses node_modules at upload; put it in the mirror as an older version of the server would have left it
    (env.repo.tree / "node_modules" / "x").mkdir(parents=True)
    (env.repo.tree / "node_modules" / "x" / "index.js").write_text("x\n")
    await env.c.run_sync()
    names = {k for k, r in env.graph.records.items() if getattr(r, "is_file", True) is not False}
    assert {"internal/build/gen.go", "lib/env/loader.py"} <= set(env.graph.records)
    assert not any(k.startswith("node_modules") for k in env.graph.records), names


async def test_tabular_data_files_are_left_unindexed_because_reading_them_needs_a_model(env):
    # data.csv ended in LLMNotConfiguredError, and a repository whose only indexable file was one ended "failed".
    push(env.repo, **{"data.csv": "a,b\n1,2\n", "a.py": "x = 1\n"})
    await env.c.run_sync()
    assert env.graph.records["data.csv"].indexing_status == "AUTO_INDEX_OFF"
    assert env.graph.records["a.py"].indexing_status == "QUEUED"


async def test_two_syncs_in_a_row_that_cannot_list_records_still_do_not_report_a_marked_file_that_has_its_record(env):
    """The first sync writes the file's manifest row without a hash; the second must not read that row as "already known to be left out"."""
    push(env.repo, **{"gen/api.py": "def f():\n    return 1\n", "src/app.py": "x = 1\n"})
    await env.c.run_sync()
    push(env.repo, **{".gitattributes": "gen/** linguist-generated\n"})
    for _ in range(3):
        with patch.object(env.c, "_stored_ids", AsyncMock(return_value=None)):
            await env.c.run_sync()
        assert "gen/api.py" in env.graph.records, "nothing can be pruned without the listing"
        assert "gen/api.py" not in env.repo.meta().get("excludedFiles", {}), "a file that still has a record is not reported as left out"
    await env.c.run_sync()  # a sync that can list the records prunes it, and only then it is reported
    assert "gen/api.py" not in env.graph.records
    assert env.repo.meta()["excludedFiles"] == {"gen/api.py": "gitattributes"}


GENERATED = "# Code generated by protoc-gen-go. DO NOT EDIT.\nx = 1\n"


def _no_listing(env):
    return patch.object(env.c, "_stored_ids", AsyncMock(return_value=None))


GENERATED = "# Generated by the protocol buffer compiler.  DO NOT EDIT!\nimport x\n" + "y = 1\n" * 10


async def test_names_that_only_look_generated_are_decided_by_the_file_and_the_refusals_are_counted(env):
    push(env.repo, **{"proto/payments_pb2.py": "def pay(amount):\n    return amount\n",       # hand-written, named like generated output
                      "gen/router.py": "def route(path):\n    return path\n",
                      "api/real_pb2.py": GENERATED, "generated/ids.py": GENERATED, "ok.py": "x = 1\n"})
    await env.c.run_sync()
    assert sorted(r for r in env.graph.records if r.endswith(".py")) == ["gen/router.py", "ok.py", "proto/payments_pb2.py"]
    assert env.repo.meta()["excludedFiles"] == {"api/real_pb2.py": "generated", "generated/ids.py": "generated"}


async def test_a_file_with_a_generator_header_is_counted_as_left_out_whatever_its_name(env):
    # Left to the indexer it was marked "not supported" after the fact and `status` could not say how many files that was.
    push(env.repo, **{"sdk/files.py": "# @generated by the SDK generator\nclass Files:\n    pass\n", "sdk/ok.py": "x = 1\n"})
    await env.c.run_sync()
    assert sorted(r for r in env.graph.records if r.endswith(".py")) == ["sdk/ok.py"]
    assert env.repo.meta()["excludedFiles"] == {"sdk/files.py": "generated"}


async def test_reading_a_record_during_the_sync_does_not_forget_the_files_refused_so_far(env):
    # The indexer fetches a record's content (stream_record -> _load_config) while the sync is still creating records.
    push(env.repo, **{f"sdk/g{i}.py": f"# @generated by a tool\nclass G{i}:\n    pass\n" for i in range(3)})
    finish = env.c._sync_finished

    async def after_a_read(*a, **k):
        await env.c._load_config()
        await finish(*a, **k)

    env.c._sync_finished = after_a_read
    await env.c.run_sync()
    assert sorted(env.repo.meta()["excludedFiles"]) == ["sdk/g0.py", "sdk/g1.py", "sdk/g2.py"]


async def test_files_that_no_commit_published_are_not_indexed_and_the_stray_ones_a_complete_manifest_removed_never_are(env):
    push_uncommitted(env.repo, **{"half.py": "h = 1\n", "keep.py": "k = 1\n"})  # uploaded, then the client stopped before committing
    await env.c.run_sync()
    assert env.graph.records == {}  # nothing is searchable until a commit publishes it
    env.repo.diff([{"path": "keep.py", "sha256": sha("k = 1\n"), "size": 6}], True, [])  # the client starts over without half.py
    env.repo.commit()
    await env.c.run_sync()
    assert sorted(r for r in env.graph.records if r.endswith(".py")) == ["keep.py"]
    assert not (env.repo.tree / "half.py").exists()


async def test_a_file_replaced_after_the_commit_is_not_indexed_and_its_old_record_stays_until_the_next_commit(env):
    push(env.repo, **{"a.py": "v = 1\n", "b.py": "w = 1\n"})
    await env.c.run_sync()
    old_rev = env.graph.records["a.py"].external_revision_id
    assert old_rev == sha("v = 1\n")
    push_uncommitted(env.repo, **{"a.py": "v = 2\n"})  # replaced on the server; the scheduled sync runs before the client's commit
    await env.c.run_sync()
    assert "a.py" in env.graph.records and env.graph.records["a.py"].external_revision_id == old_rev  # kept, not retired as gone, not re-indexed
    assert env.graph.deleted == [] and (env.repo.tree / "a.py").read_text() == "v = 1\n"  # what the indexer reads is still the indexed version
    env.repo.diff([], False, ["b.py"])  # a deletion is staged the same way
    await env.c.run_sync()
    assert "b.py" in env.graph.records and env.graph.deleted == []
    env.repo.commit()
    await env.c.run_sync()
    assert env.graph.records["a.py"].external_revision_id == sha("v = 2\n")
    assert "b.py" not in env.graph.records


async def test_a_damaged_state_file_fails_the_sync_instead_of_retiring_every_record(env):
    push(env.repo, **{"a.py": "a = 1\n"})
    await env.c.run_sync()
    assert "a.py" in env.graph.records
    (env.repo.dir / "repo.json").write_text("{not json")
    with pytest.raises(store.StoreError):
        await env.c.run_sync()
    assert "a.py" in env.graph.records and env.graph.deleted == []


async def test_a_committed_file_whose_name_holds_a_percent_sign_is_indexed(env):
    push(env.repo, **{"a%b.py": "x = 1\n", "ok.py": "y = 1\n"})
    await env.c.run_sync()
    assert sorted(r for r in env.graph.records if r.endswith(".py")) == ["a%25b.py", "ok.py"]  # the stored form of a literal "%"


async def test_a_gitattributes_rule_matches_a_name_with_a_literal_percent_sign_as_the_commit_does(env):
    from app.connectors.sources.local_repo import code_rule

    files = {".gitattributes": "src/100%.py linguist-generated\nlib/50%.py -linguist-vendored\n", "src/100%.py": "x = 1\n",
             "third_party/a.py": "y = 1\n", "lib/50%.py": "z = 1\n", "ok.py": "w = 1\n"}
    push(env.repo, **files)
    await env.c.run_sync()
    assert "src/100%25.py" not in env.graph.records  # stored form of the literal name
    assert env.repo.meta()["excludedFiles"] == {"src/100%25.py": "gitattributes", "third_party/a.py": "ignored_path"}
    rules = code_rule.read_linguist(env.repo.current_tree())
    for rel in ("src/100%.py", "lib/50%.py"):  # the commit judges the manifest's literal path
        stored = env.repo.current_tree() / rel
        expected = code_rule.is_code_record(rel, lambda stored=stored: code_rule.read_head(stored), rules)
        assert isinstance(env.graph.records.get(scan.safe_name(rel)), CodeFileRecord) == expected, rel


async def test_classifying_a_file_reads_it_off_the_event_loop(env):
    import threading

    main = threading.get_ident()
    seen = []
    real = env.c._file_record

    def spy(*a, **k):
        seen.append(threading.get_ident())
        return real(*a, **k)

    env.c._file_record = spy
    push(env.repo, **{"a.py": "a = 1\n", "gen.py": "# @generated\nx = 1\n"})
    await env.c.run_sync()
    assert seen and all(t != main for t in seen)


async def test_a_content_read_returns_the_committed_bytes_while_a_replacement_waits_for_its_commit(env):
    push(env.repo, **{"a.py": "v = 1\n"})
    await env.c.run_sync()
    record = env.graph.records["a.py"]
    push_uncommitted(env.repo, **{"a.py": "v = 2\n"})  # staged: the upload has landed, the commit has not
    response = await env.c.stream_record(record)
    body = b"".join([chunk async for chunk in response.body_iterator])
    assert body == b"v = 1\n"  # what the record was indexed from, not the upload
    assert env.repo.staged_bytes("a.py") == b"v = 2\n"


async def test_a_sync_that_runs_while_a_commit_lands_reads_one_generation_from_start_to_end(env):
    push(env.repo, **{"a.py": "v = 1\n", "b.py": "w = 1\n", "c.py": "z = 1\n"})
    env.repo.commit()
    old_name = env.repo.current_tree().name
    push_uncommitted(env.repo, **{"a.py": "v = 2\n", "d.py": "n = 1\n"})
    real_walk = scan.walk
    committed_during = []

    def walk(*a, **k):  # the commit lands after the walk has listed the first file
        for i, entry in enumerate(real_walk(*a, **k)):
            yield entry
            if i == 0:
                committed_during.append(env.repo.commit())

    with patch.object(scan, "walk", walk):
        await env.c.run_sync()
    assert committed_during and env.repo.current_tree().name != old_name  # the commit did land mid-sync
    # the sync saw the old tree whole: old content, and none of the new commit's files
    assert sorted(r for r in env.graph.records if r.endswith(".py")) == ["a.py", "b.py", "c.py"]
    assert env.graph.records["a.py"].external_revision_id == sha("v = 1\n")
    assert (env.repo.generations / old_name).exists()  # marked by the sync that read it, so the commit left it
    # the next sync reads the new generation whole
    await env.c.run_sync()
    assert env.graph.records["a.py"].external_revision_id == sha("v = 2\n") and "d.py" in env.graph.records


async def test_a_failed_commit_indexes_nothing_of_it(env, monkeypatch):
    push(env.repo, **{"a.py": "v = 1\n"})
    await env.c.run_sync()
    push_uncommitted(env.repo, **{"a.py": "v = 2\n", "new.py": "n = 1\n"})
    real_link, real_copy = store.os.link, store.shutil.copy2
    monkeypatch.setattr(store.os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("disk went away")))
    monkeypatch.setattr(store.shutil, "copy2", lambda *a, **k: (_ for _ in ()).throw(OSError("disk went away")))
    monkeypatch.setattr(store, "_clone_or_copy", lambda *a, **k: (_ for _ in ()).throw(OSError("disk went away")))
    with pytest.raises(OSError):
        env.repo.commit()
    monkeypatch.setattr(store.os, "link", real_link)
    monkeypatch.setattr(store.shutil, "copy2", real_copy)
    await env.c.run_sync()
    assert sorted(r for r in env.graph.records if r.endswith(".py")) == ["a.py"]
    assert env.graph.records["a.py"].external_revision_id == sha("v = 1\n")


async def test_the_event_loop_stays_responsive_while_a_commit_holds_the_repository_lock(env):
    import asyncio
    import threading

    push(env.repo, **{"a.py": "a = 1\n"})
    held, release, freed = threading.Event(), threading.Event(), threading.Event()

    def commit_in_progress():  # a large commit: it holds the repository lock for a while
        with env.repo._lock:
            held.set()
            release.wait(10)
        freed.set()

    holder = threading.Thread(target=commit_in_progress)
    holder.start()
    held.wait()
    sync = asyncio.create_task(env.c.run_sync())  # pinning a generation waits for that lock
    for _ in range(15):
        await asyncio.sleep(0.02)
    # The loop ran its fifteen turns while the commit still held the lock: shown by order, not by the loop's longest
    # gap (which a busy runner stretches). A pin that waited for the lock on the loop would let these turns run only
    # after the commit gave the lock up.
    assert not freed.is_set(), "the loop was blocked until the commit freed the repository lock"
    assert holder.is_alive() and not sync.done()
    release.set()
    holder.join()
    await sync
    assert "a.py" in env.graph.records


async def test_the_commit_and_the_sync_agree_on_which_files_are_code_records(env):
    from app.connectors.sources.local_repo import code_rule

    files = {"a.py": "a = 1\n", "web/node_modules/app.js": "var a = 1;\n", "app.min.js": "var a=1;\n", "third_party/lib.py": "def f():\n    return 1\n",
             "sdk/files.py": "# @generated by the SDK generator\nclass Files:\n    pass\n", "gen/router.py": "def route(p):\n    return p\n",
             "api/real_pb2.py": "# Generated by the protocol buffer compiler.  DO NOT EDIT!\nimport x\n", "README.md": "# x\n", "src/main.ts": "export const a = 1;\n",
             "marked/api.py": "def f():\n    return 1\n", "vendored/lib.py": "def g():\n    return 1\n",
             ".gitattributes": "marked/** linguist-generated\nvendored/** -linguist-vendored\nthird_party/** -linguist-vendored\n"}
    push(env.repo, **files)
    await env.c.run_sync()
    rules = code_rule.read_linguist(env.repo.current_tree())
    for rel in files:
        stored = env.repo.current_tree() / rel
        expected = code_rule.is_code_record(rel, lambda stored=stored: code_rule.read_head(stored), rules)
        indexed = rel in env.graph.records and type(env.graph.records[rel]).__name__ == "CodeFileRecord"
        assert indexed == expected, rel


def test_the_extension_filter_offers_the_repository_text_types_after_the_indexable_ones():
    fields = LocalRepoConnector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]
    options = next(f for f in fields if f["name"] == "file_extensions")["options"]
    ids = [o.id for o in options]
    # pl, pm, zsh and sql are offered with the indexable types since they have grammars (CG32 S2).
    repository_text = ["vue", "svelte", "r", "ex", "exs", "erl", "hs", "clj", "cljs", "fish", "ps1",
                       "scss", "sass", "less", "proto", "graphql", "gql", "tf", "tfvars", "css",
                       "m", "mm", "gn", "gni", "mojom", "test-mojom", "idl", "webidl", "pdl", "grdp"]
    start = ids.index("vue")
    assert ids[start:start + 30] == repository_text
    assert ids[start - 1] == "pptm" and ids[start + 30] == file_types.EXCLUDE_ONLY_EXTENSIONS[0]
    assert len(ids) == len(set(ids)) == 155
    assert {o.id: o.label for o in options}["tfvars"] == ".tfvars"


# Existing behaviour pinned: a saved filter is matched by extension string and never reads the option list.
EXCLUDABLE = "infra/main.tf"
REPO_FILES = {EXCLUDABLE: 'region = "eu"\n', "src/App.vue": "<template><p/></template>\n", "src/app.py": "x = 1\n"}


def ext_filter(operator, value):
    return FilterCollection(filters=[Filter(key="file_extensions", value=value, type=FilterType.MULTISELECT, operator=operator)])


@pytest.mark.parametrize(
    ("sync_filters", "kept"),
    [
        (FilterCollection(), {EXCLUDABLE, "src/App.vue", "src/app.py"}),
        (ext_filter(MultiselectOperator.IN, ["py"]), {"src/app.py"}),
        (ext_filter(MultiselectOperator.NOT_IN, ["zip"]), {EXCLUDABLE, "src/App.vue", "src/app.py"}),
        (ext_filter(MultiselectOperator.NOT_IN, [EXCLUDABLE.rsplit(".", 1)[1]]), {"src/App.vue", "src/app.py"}),
    ],
)
async def test_a_saved_extension_filter_decides_which_repository_files_get_a_record(env, sync_filters, kept):
    push(env.repo, **REPO_FILES)
    with patch.object(mod, "load_connector_filters", AsyncMock(return_value=(sync_filters, FilterCollection()))):
        await env.c.run_sync()
    assert {k for k in env.graph.records if k in REPO_FILES} == kept


async def test_excluding_an_extension_deletes_the_record_an_earlier_sync_made(env):
    push(env.repo, **REPO_FILES)
    await env.c.run_sync()
    assert EXCLUDABLE in env.graph.records
    excluded = ext_filter(MultiselectOperator.NOT_IN, [EXCLUDABLE.rsplit(".", 1)[1]])
    with patch.object(mod, "load_connector_filters", AsyncMock(return_value=(excluded, FilterCollection()))):
        await env.c.run_sync()
    assert EXCLUDABLE not in env.graph.records and "src/app.py" in env.graph.records


# One path per family of file_role.is_sensitive_path; placeholder contents, never key-shaped text.
CREDENTIALS = (".env", ".env.production", "deploy/prod.env", "id_rsa", "terraform.tfstate", "credentials.json", "infra/prod.tfvars", ".npmrc", "tls/server.pem")


async def test_credential_files_get_no_record_and_are_counted_as_left_out_while_code_and_env_templates_are_kept(env):
    # The git connectors drop these by name; here every one used to become a FILE record whose text was embedded.
    push(env.repo, **dict.fromkeys(CREDENTIALS, "A=1\n"), **{"src/app.py": "x = 1\n", ".env.example": "A=\n", ".env.sample": "A=\n", "README.md": "# shop\n"})
    await env.c.run_sync()
    # no folder record either for deploy/, infra/ and tls/, which hold only credential files
    assert sorted(env.graph.records) == [".env.example", ".env.sample", "README.md", "src", "src/app.py"]
    assert env.repo.meta()["excludedFiles"] == dict.fromkeys(CREDENTIALS, "sensitive")


async def test_a_credential_file_indexed_before_the_rule_loses_its_record_and_its_folder_on_the_next_sync(env):
    push(env.repo, **{".env": "A=1\n", "tls/server.pem": "A=1\n", "app.py": "x = 1\n"})
    with patch.object(mod, "is_sensitive_path", lambda path: False, create=True):  # the sync before the rule
        await env.c.run_sync()
    assert {".env", "tls", "tls/server.pem"} <= set(env.graph.records)
    await env.c.run_sync()  # nothing pushed in between: same mtime and size, so no file is read again
    assert sorted(env.graph.records) == ["app.py"]
    assert {".env", "tls", "tls/server.pem"} <= set(env.graph.deleted)
    assert env.repo.meta()["excludedFiles"] == {".env": "sensitive", "tls/server.pem": "sensitive"}


async def test_a_credential_file_is_never_read_even_when_its_name_has_a_language(env):
    push(env.repo, **{"id_rsa": "A=1\n"})
    env.c._inspect = MagicMock(side_effect=AssertionError("a credential file was read"))
    with patch.object(mod, "detect_language", lambda name: "python"):  # the rule must not depend on the language table
        await env.c.run_sync()
    assert env.graph.records == {}


async def test_the_sync_summary_counts_the_credential_files_and_no_log_line_carries_their_contents(env, caplog):
    push(env.repo, **{"id_rsa": "PLACEHOLDER-BODY\n", "a.py": "x = 1\n"})
    env.c.logger = logging.getLogger("test.local_repo.credentials")
    with caplog.at_level(logging.DEBUG, logger="test.local_repo.credentials"):
        await env.c.run_sync()
        await env.c.run_sync()  # a later sync over the same files still counts them
    assert caplog.text.count("1 files left out by path rules") == 2
    assert "PLACEHOLDER-BODY" not in caplog.text


async def test_a_full_sync_keeps_the_links_of_a_committed_file_it_could_not_read_and_unlinks_only_what_is_gone(env):
    push(env.repo, **{"src/app.py": "def run():\n    return 1\n", "lib/util.py": "u = 1\n", "gone.py": "g = 1\n"})
    await env.c.run_sync()
    assert set(env.graph.records) == {"src", "src/app.py", "lib", "lib/util.py", "gone.py"}
    env.repo.diff([], False, ["gone.py"])
    env.repo.commit()
    real = scan.safe_open

    def flaky(root, rel, max_links=1):
        if rel == "lib/util.py":
            raise scan.PathRefused("cannot open: Permission denied")
        return real(root, rel, max_links)

    with patch.object(scan, "safe_open", flaky):
        unlinked = await full_sync_unlinks(env.c, env.graph)
    assert "gone.py" in env.graph.deleted and "gone.py" not in env.graph.records
    assert unlinked & {"lib", "lib/util.py"} == set()  # committed and still in the mirror: unreadable this run is not gone


async def test_a_full_sync_does_not_keep_a_file_the_extension_filter_now_excludes_even_if_another_is_unreadable(env):
    push(env.repo, **REPO_FILES)
    await env.c.run_sync()
    excluded_id = env.graph.records[EXCLUDABLE].id
    held = {env.graph.records[r].id for r in ("src", "src/app.py")}
    excluded = ext_filter(MultiselectOperator.NOT_IN, [EXCLUDABLE.rsplit(".", 1)[1]])
    real = scan.safe_open

    def flaky(root, rel, max_links=1):
        if rel == "src/app.py":
            raise scan.PathRefused("cannot open: Permission denied")
        return real(root, rel, max_links)

    with patch.object(mod, "load_connector_filters", AsyncMock(return_value=(excluded, FilterCollection()))), \
            patch.object(scan, "safe_open", flaky):
        unlinked = await full_sync_unlinks(env.c, env.graph)
    assert EXCLUDABLE in env.graph.deleted and excluded_id not in env.graph.kept
    assert held <= set(env.graph.kept) and unlinked & {"src", "src/app.py"} == set()


# --- large repositories: folders named like build output, and text the indexer has no reader for by mime --------------------------------

async def test_a_pushed_repository_keeps_source_under_build_and_out_and_still_drops_dependency_folders(env):
    push(env.repo, **{"build/config/gen.py": "A = 1\n", "out/tools/run.py": "B = 2\n", "dist/main.py": "C = 3\n", "app.py": "D = 4\n",
                      "node_modules/x/index.js": "x\n", "third_party/lib.py": "def f():\n    return 1\n"})
    await env.c.run_sync()
    recs = env.graph.records
    for rel in ("build/config/gen.py", "out/tools/run.py", "dist/main.py"):
        assert type(recs[rel]).__name__ == "CodeFileRecord", rel
    assert "node_modules/x/index.js" not in recs
    assert type(recs.get("third_party/lib.py")).__name__ != "CodeFileRecord"  # a dependency folder is still not code


@pytest.mark.parametrize("name", ["a.xml", "x.patch", "x.diff", "doc.rst", "pyproject.toml", "Makefile", "DEPS", "BUILD.gn", "setup.cfg", "settings.ini", "a.plist", "ui.grd", "app.webmanifest", "x.geojson", "t.tmpl"])
async def test_a_text_file_without_a_reader_for_its_guessed_mime_is_read_as_text(env, name):
    push(env.repo, **{name: "key = value\n"})
    await env.c.run_sync()
    rec = env.graph.records[name]
    ext = rec.extension
    decision = file_types.gate_decision(mime=rec.mime_type, extension=ext, record_name=name, is_code_file=False, code_file_extension=None)
    assert decision.supported, (name, rec.mime_type)


async def test_a_mime_the_indexer_reads_is_left_as_it_was(env):
    push(env.repo, **{"data.json": "{}\n", "page.html": "<p>x</p>\n", "notes.md": "# x\n", "a.csv": "a,b\n1,2\n"})
    await env.c.run_sync()
    recs = env.graph.records
    assert [recs[k].mime_type for k in ("data.json", "page.html", "notes.md", "a.csv")] == ["application/json", "text/html", "text/markdown", "text/csv"]


def test_the_connector_text_names_no_cli_command_that_does_not_exist():
    meta = LocalRepoConnector._connector_metadata
    assert "pipeshub index" not in repr(meta)


async def test_a_bundle_committed_under_dist_or_build_is_left_out_as_generated_and_handwritten_code_there_is_kept(env):
    bundle = "module.exports =\n/******/ (() => { // webpackBootstrap\n/******/ var m = {};\n" + "var a = 1;\n" * 50
    tsc = '"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\nexports.run = void 0;\n'
    push(env.repo, **{"dist/index.js": bundle, "build/bundle.js": bundle, "lib/main.js": tsc, "dist/tool.js": "const a = 1;\nmodule.exports = a;\n"})
    await env.c.run_sync()
    recs = env.graph.records
    for rel in ("dist/index.js", "build/bundle.js", "lib/main.js"):
        assert type(recs.get(rel)).__name__ != "CodeFileRecord", rel
    assert type(recs["dist/tool.js"]).__name__ == "CodeFileRecord"


# --- identical files: every path gets its own inode, so the sync's walk (which skips a file with many links) sees them all ----------------

CORPUS_LIKE = {  # (copies, content): the empty file, a few contents with 8 or more copies, and unique ones
    **{f"empty/p{i}/__init__.py": "" for i in range(40)},
    **{f"owners/d{i}/OWNERS": "someone@example.com\n" for i in range(12)},
    **{f"meta/d{i}/DIR_METADATA": "team: x\n" for i in range(9)},
    **{f"u/f{i}.py": f"x = {i}\n" for i in range(10)},
}


async def test_identical_files_get_their_own_inodes_and_all_become_records(env):
    push(env.repo, **CORPUS_LIKE)
    await env.c.run_sync()
    tree = env.repo.current_tree()
    assert len(env.graph.records) >= len(CORPUS_LIKE)  # a record for every file (plus the folders)
    for path in CORPUS_LIKE:
        assert path in env.graph.records, f"{path} was dropped by the walk"
    inodes = {(tree / p).stat().st_ino for p in CORPUS_LIKE if CORPUS_LIKE[p]}
    assert len(inodes) == len({p for p in CORPUS_LIKE if CORPUS_LIKE[p]})  # no two paths share an inode


async def test_a_second_path_staged_after_the_first_was_committed_does_not_share_its_inode(env):
    push(env.repo, **{"a/OWNERS": "someone\n"})
    first = env.repo.current_tree()
    for i in range(12):  # path after path, one build each, with the same bytes: the cross-build case
        push(env.repo, **{f"b{i}/OWNERS": "someone\n"})
    tree = env.repo.current_tree()
    assert tree != first
    assert max((tree / p).stat().st_nlink for p in ["a/OWNERS"] + [f"b{i}/OWNERS" for i in range(12)]) <= 2
    await env.c.run_sync()
    assert all(f"b{i}/OWNERS" in env.graph.records for i in range(12)) and "a/OWNERS" in env.graph.records


async def test_the_walk_skips_what_a_shared_inode_would_leave_with_too_many_links(env, monkeypatch):
    """Negative control: linking every path of one content to one object (what content addressing alone would do) loses files in the walk."""
    import os

    def share_one_inode(self, src, dest, *, own_inode):
        os.link(src, dest)

    monkeypatch.setattr(store.Repo, "_place", share_one_inode)
    push(env.repo, **{f"d{i}/OWNERS": "someone\n" for i in range(20)})
    await env.c.run_sync()
    assert sum(1 for i in range(20) if f"d{i}/OWNERS" in env.graph.records) < 20

async def test_a_tracked_file_that_the_mirrors_own_gitignore_matches_still_gets_a_record(env):
    # The client applied .gitignore before it pushed: a file it sent is one git tracks, whatever a pattern says (git keeps tracking it).
    push(env.repo, **{".gitignore": "build/\n*.tmp\n", "build/tool.py": "def f():\n    return 1\n", "keep.tmp": "x = 1\n", "app.py": "A = 1\n"})
    await env.c.run_sync()
    recs = env.graph.records
    assert type(recs.get("build/tool.py")).__name__ == "CodeFileRecord"
    assert "keep.tmp" in recs


async def test_a_repository_synced_under_an_older_selection_rule_is_decided_again_instead_of_keeping_its_cached_rows(env):
    import json

    push(env.repo, **{"bin/run.py": "def run():\n    return 1\n", "page.xml": "<a/>\n"})
    await env.c.run_sync()
    # Make the state an older rule left: both rows cached as "left out" (empty hash), no records, and the root as that version recorded it.
    doc = env.c.record_sync_point.doc
    rows = [[r[0], r[1], r[2], ""] for r in json.loads(doc["files"])]
    doc["files"] = json.dumps(rows)
    doc["root"] = env.c._repo_dir
    env.graph.records.pop("bin/run.py", None)
    env.graph.records.pop("page.xml", None)
    await env.c.run_sync()
    assert type(env.graph.records.get("bin/run.py")).__name__ == "CodeFileRecord"
    assert "page.xml" in env.graph.records


async def test_an_unchanged_repository_is_not_read_again_by_the_next_sync(env):
    push(env.repo, **{"app.py": "A = 1\n"})
    await env.c.run_sync()
    root_before = env.c.record_sync_point.doc["root"]
    with patch.object(env.c, "_inspect", side_effect=AssertionError("re-read an unchanged file")):
        await env.c.run_sync()
    assert env.c.record_sync_point.doc["root"] == root_before


async def test_a_minified_body_under_dist_is_left_out_but_a_long_line_elsewhere_and_short_dist_source_are_kept(env):
    one_line = "var a=1;" * 2000  # over 8 KB, one line, no generator marker
    push(env.repo, **{"dist/app.js": one_line, "src/data.js": one_line, "dist/tool.js": "const a = 1;\nmodule.exports = a;\n", "build/config/gen.py": "A = 1\n"})
    await env.c.run_sync()
    recs = env.graph.records
    assert type(recs.get("dist/app.js")).__name__ != "CodeFileRecord"
    assert type(recs["dist/tool.js"]).__name__ == "CodeFileRecord" and type(recs["build/config/gen.py"]).__name__ == "CodeFileRecord"
    assert type(recs["src/data.js"]).__name__ == "CodeFileRecord"


def test_a_head_read_that_failed_does_not_make_an_admitted_file_generated():
    from app.connectors.sources.local_repo import code_rule

    for rel in ("dist/tool.js", "build/config/gen.py", "src/app.py"):
        assert code_rule.decide(rel, lambda: None)[0] is True, rel  # the file is kept; the read fails visibly later
    assert code_rule.decide("gen/x.py", lambda: None)[0] is False  # a look-alike name that cannot be read stays out


async def test_a_file_whose_head_cannot_be_read_keeps_its_stored_state_and_is_classified_again_at_the_next_sync(env):
    # The file is read whole by the sync (its hash) but not at its head, once: a transient open error. It is not "generated", and it is not
    # recorded as done either: the record it had stays, and the next sync decides it with a head that reads.
    push(env.repo, **{"dist/app.js": "var a = 1;\n", "keep.py": "k = 1\n"})
    await env.c.run_sync()
    assert {"dist/app.js", "keep.py"} <= set(env.graph.records)
    push(env.repo, **{"dist/app.js": "var a = 2;\n"})
    real_head, fail = env.c._head, [True]
    env.c._head = lambda entry: None if fail[0] and entry.rel == "dist/app.js" else real_head(entry)
    env.graph.new_calls.clear()
    await env.c.run_sync()
    assert "dist/app.js" in env.graph.records, "the record it had is not deleted by a read that failed"
    assert env.graph.new_calls == [], "nothing was written on a classification that could not be made"
    fail[0] = False
    await env.c.run_sync()
    assert env.graph.new_calls == [["dist/app.js"]], "the next sync classifies it again, though the file did not change"


async def test_long_lines_of_source_that_cannot_be_minified_are_kept_under_a_build_folder(env):
    long_py = "DATA = [" + ", ".join(str(i) for i in range(4000)) + "]\n"  # one line over 8 KB
    push(env.repo, **{"build/data_table.py": long_py, "out/blob.json": '{"a": [' + ", ".join(["1"] * 8000) + "]}\n", "dist/app.js": "var a=1;" * 2000})
    await env.c.run_sync()
    recs = env.graph.records
    assert type(recs["build/data_table.py"]).__name__ == "CodeFileRecord"
    assert "out/blob.json" in recs
    assert type(recs.get("dist/app.js")).__name__ != "CodeFileRecord"


def test_the_api_text_says_a_pushed_gitignore_and_folder_names_are_the_clients_business():
    import re
    from pathlib import Path

    yaml_text = (Path(__file__).resolve().parents[7] / "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml").read_text()
    section = re.search(r"- name: Local Repositories\n\s+description: \|\n(.*?)\n  - name:", yaml_text, re.S).group(1)
    assert "does not apply a pushed `.gitignore`" in section and "build output" in section


def test_a_minified_stylesheet_under_dist_is_left_out_but_other_long_lines_are_kept():
    from app.connectors.sources.local_repo import code_rule

    minified = b"a{b:c}" * 3000  # over 8 KB, one line, no generator marker
    assert code_rule.decide("dist/app.css", lambda: minified)[:1] == (False,)
    assert code_rule.decide("dist/app.js", lambda: minified)[:1] == (False,)
    assert code_rule.decide("src/app.css", lambda: minified)[:1] == (True,)  # outside build output a long line is source
    assert code_rule.decide("dist/data.json", lambda: minified)[:1] == (True,)  # not a type that is minified


# ---- a repository removed under a sync: one refusal, on every path -----------------------------------------------------------------------------
@pytest.mark.parametrize("snapshots", [False, True])
def test_opening_a_file_of_a_removed_repository_gives_the_one_refusal(env, monkeypatch, snapshots):
    monkeypatch.setenv("PIPESHUB_LOCAL_REPO_READ_SNAPSHOTS", "1" if snapshots else "0")
    push(env.repo, **{"a.py": "a = 1\n"})
    env.c._repo_key = KEY
    env.c.root = env.repo.current_tree()
    env.repo.destroy()
    with pytest.raises(scan.PathRefused, match="or it was removed"):
        env.c._open_for_reading("a.py")


async def test_a_sync_whose_repository_was_removed_does_not_blame_its_lease(env):
    push(env.repo, **{"a.py": "a = 1\n"})
    env.c._repo_key = KEY
    env.c._lease = {"id": 1, "g": 1, "seconds": 60, "lost": True}
    env.repo.destroy()
    with pytest.raises(scan.WalkFailed, match="or it was removed"):
        await env.c._before_delete()


async def test_newly_code_typed_files_on_paths_the_code_rule_leaves_out_keep_a_record(env):
    """.idl, .mojom, .proto and BUILD.gn under a vendored tree were plain records read as text; they stay records."""
    files = {
        "third_party/blink/renderer/core/dom/node.idl": "interface Node {};\n",
        "third_party/blink/public/mojom/frame/frame.mojom": "module blink.mojom;\n",
        "third_party/android/proto/avd.proto": 'syntax = "proto3";\n',
        "base/third_party/cityhash/BUILD.gn": 'source_set("cityhash") {}\n',
        "chrome/app/a.idl": "interface A {};\n",
    }
    push(env.repo, **files)
    with patch.object(folder_mod, "detect_language", lambda _name: None):
        await env.c.run_sync()  # the previous build: every one a plain record
    assert set(files) <= set(env.graph.records)
    await env.c.run_sync()
    assert set(files) <= set(env.graph.records) and not env.graph.deleted
    assert env.graph.records["chrome/app/a.idl"].record_type == RecordType.CODE_FILE
    assert env.graph.records["third_party/blink/renderer/core/dom/node.idl"].record_type == RecordType.FILE


async def test_edited_source_on_paths_the_code_rule_leaves_out_keeps_its_record(env):
    """An edited .idl or BUILD.gn under a vendored tree is filed again as a plain record, never dropped."""
    files = {"third_party/blink/node.idl": "interface Node {};\n", "base/third_party/cityhash/BUILD.gn": "group(\"a\") {}\n"}
    push(env.repo, **files)
    with patch.object(folder_mod, "detect_language", lambda _name: None):
        await env.c.run_sync()
    assert set(files) <= set(env.graph.records)
    push(env.repo, **{rel: body + "# edited\n" for rel, body in files.items()})
    await env.c.run_sync()
    assert set(files) <= set(env.graph.records) and not env.graph.deleted
    assert all(env.graph.records[rel].record_type == RecordType.FILE for rel in files)


async def test_settled_left_out_source_is_not_filed_again_on_an_unchanged_sync(env):
    files = {f"third_party/blink/n{i}.idl": f"interface N{i} {{}};\n" for i in range(5)}
    push(env.repo, **files, **{"src/app.py": "def run():\n    return 1\n"})
    await env.c.run_sync()
    asked: list[str] = []
    real = env.c._file_record

    def spy(entry, sha, manual_only):
        asked.append(entry.rel)
        return real(entry, sha, manual_only)

    with patch.object(env.c, "_file_record", spy):
        await env.c.run_sync()
    assert [rel for rel in asked if rel in files] == [], "a settled left-out file was looked at again"
    assert set(files) <= set(env.graph.records) and not env.graph.deleted


async def test_the_candidate_scan_runs_off_the_event_loop(env):
    import threading

    push(env.repo, **{"src/app.py": "def run():\n    return 1\n"})
    await env.c.run_sync()
    loop_thread = threading.get_ident()
    seen: list[int] = []
    real = env.c._refile_candidates

    def spy(prev, kinds):
        seen.append(threading.get_ident())
        return real(prev, kinds)

    with patch.object(env.c, "_refile_candidates", spy):
        await env.c.run_sync()
    assert seen and loop_thread not in seen


# A .gitattributes as repositories write them: CRLF, a comment, an attribute that is not linguist's, an unanchored and a deep anchored pattern.
GITATTRIBUTES = ("# generated and vendored code\r\n*.png binary\r\n*.min.js linguist-generated\r\n*.bundle.js linguist-generated\r\n"
                 "docs/test-plan/generated/** linguist-generated\r\nthird/** linguist-vendored\r\n")
LINGUIST_FILES = {
    "src/app.py": "def run():\n    return 1\n",
    "public/app.bundle.js": "export function call(x) {\n  return x;\n}\n",
    "docs/test-plan/generated/inventory.md": "# inventory\n- a\n",
    "third/lib.py": "def helper():\n    return 1\n",
    "README.md": "# shop\n",
}
MARKED = {"public/app.bundle.js", "docs/test-plan/generated/inventory.md", "third/lib.py"}


async def test_files_the_gitattributes_marks_get_no_record_whatever_their_type_and_are_never_read(env):
    push(env.repo, **{".gitattributes": GITATTRIBUTES, **LINGUIST_FILES})
    inspected: list[str] = []
    real = env.c._inspect
    with patch.object(env.c, "_inspect", lambda e: inspected.append(e.rel) or real(e)):
        await env.c.run_sync()
    assert sorted(r for r in env.graph.records if "." in r.rsplit("/", 1)[-1]) == [".gitattributes", "README.md", "src/app.py"]
    assert {"public", "third", "docs"}.isdisjoint(env.graph.records)  # no folder holds a file that is left
    assert env.repo.meta()["excludedFiles"] == dict.fromkeys(MARKED, "gitattributes")
    assert MARKED.isdisjoint(inspected)


async def test_local_repo_and_the_repo_connectors_leave_out_the_same_marked_files(env):
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
    from app.modules.parsers.code_parser.path_policy import PathPolicy

    push(env.repo, **{".gitattributes": GITATTRIBUTES, **LINGUIST_FILES})
    await env.c.run_sync()
    policy = PathPolicy(linguist=parse_linguist_exclusions(GITATTRIBUTES))
    assert {p for p in LINGUIST_FILES if p not in env.graph.records} == {p for p in LINGUIST_FILES if not policy.keeps_file(p)} == MARKED


async def test_marking_files_after_they_were_indexed_removes_their_records_and_their_folders(env):
    push(env.repo, **LINGUIST_FILES)
    await env.c.run_sync()
    assert MARKED | {"public", "third"} <= set(env.graph.records)
    push(env.repo, **{".gitattributes": GITATTRIBUTES})
    await env.c.run_sync()
    assert MARKED.isdisjoint(env.graph.records) and MARKED | {"public", "third"} <= set(env.graph.deleted)
    assert {"src/app.py", "README.md"} <= set(env.graph.records)


async def test_unmarking_files_gives_them_records_again_although_their_bytes_did_not_change(env):
    push(env.repo, **{".gitattributes": GITATTRIBUTES, **LINGUIST_FILES})
    await env.c.run_sync()
    assert MARKED.isdisjoint(env.graph.records)
    push(env.repo, **{".gitattributes": "*.png binary\n"})  # no linguist rule left
    await env.c.run_sync()
    assert MARKED <= set(env.graph.records)
    assert env.repo.meta()["excludedFiles"] == {}


async def test_editing_a_marked_file_still_gives_it_no_record(env):
    push(env.repo, **{".gitattributes": GITATTRIBUTES, **LINGUIST_FILES})
    await env.c.run_sync()
    push(env.repo, **{"third/lib.py": "def helper():\n    return 2\n"})
    await env.c.run_sync()
    assert "third/lib.py" not in env.graph.records


async def test_unsetting_the_mark_gives_a_record_to_unchanged_source_the_path_rule_left_out(env):
    push(env.repo, **{"third_party/lib.py": "def helper():\n    return 1\n", "src/app.py": "x = 1\n"})
    await env.c.run_sync()
    assert "third_party/lib.py" not in env.graph.records
    push(env.repo, **{".gitattributes": "third_party/** -linguist-vendored\n"})
    await env.c.run_sync()
    assert isinstance(env.graph.records.get("third_party/lib.py"), CodeFileRecord)


async def test_removing_the_unset_line_retires_the_record_of_unchanged_source_the_path_rule_leaves_out(env):
    push(env.repo, **{".gitattributes": "third_party/** -linguist-vendored\n", "third_party/lib.py": "def helper():\n    return 1\n",
                      "src/app.py": "x = 1\n"})
    await env.c.run_sync()
    assert "third_party/lib.py" in env.graph.records
    push(env.repo, **{".gitattributes": "*.png binary\n"})
    await env.c.run_sync()
    assert "third_party/lib.py" not in env.graph.records and "third_party/lib.py" in env.graph.deleted


GENERATED = "# Code generated by protoc-gen-go. DO NOT EDIT.\nx = 1\n"


def _no_listing(env):
    return patch.object(env.c, "_stored_ids", AsyncMock(return_value=None))


async def _marked_with_its_record(env, **more):
    push(env.repo, **{"gen/api.py": "def f():\n    return 1\n", "src/app.py": "x = 1\n", **more})
    await env.c.run_sync()
    push(env.repo, **{".gitattributes": "gen/** linguist-generated\n"})


async def test_a_listing_sync_whose_prune_fails_keeps_the_file_unconfirmed_for_the_next_sync_that_cannot_list(env):
    await _marked_with_its_record(env)
    with patch.object(env.c, "_delete", AsyncMock(side_effect=lambda ids: list(ids))):  # it can list, but no delete succeeds
        await env.c.run_sync()
    assert "gen/api.py" in env.graph.records and "gen/api.py" not in env.repo.meta().get("excludedFiles", {})
    with _no_listing(env):
        await env.c.run_sync()
    assert "gen/api.py" in env.graph.records
    assert "gen/api.py" not in env.repo.meta().get("excludedFiles", {}), "its record was not retired by any sync, so it is not reported"
    await env.c.run_sync()
    assert "gen/api.py" not in env.graph.records and env.repo.meta()["excludedFiles"] == {"gen/api.py": "gitattributes"}


async def test_a_file_reported_by_a_listing_sync_stays_reported_while_a_later_sync_cannot_list(env):
    await _marked_with_its_record(env)
    with _no_listing(env):
        await env.c.run_sync()
    await env.c.run_sync()  # it can list: the record is pruned and the file is reported
    assert env.repo.meta()["excludedFiles"] == {"gen/api.py": "gitattributes"}
    with _no_listing(env):
        await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"gen/api.py": "gitattributes"}, "a listing outage does not take back a report that was true"


async def test_a_withheld_reason_survives_a_new_connector_instance(env):
    push(env.repo, **{"a.py": "x = 1\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    push(env.repo, **{"a.py": GENERATED})  # generated by its content, not by a rule
    with _no_listing(env):
        await env.c.run_sync()
    env.c._excluded.clear()  # a new instance knows nothing of this run's decisions; an unchanged file is not decided again
    for _ in range(2):
        await env.c.run_sync()
        env.c._excluded.clear()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}


async def test_a_sync_point_from_before_the_marker_existed_is_read_as_unknown_not_as_confirmed(env):
    await _marked_with_its_record(env)
    with _no_listing(env):
        await env.c.run_sync()
    env.c.record_sync_point.doc.pop("unconfirmed")  # what the sync point of the previous release holds
    with _no_listing(env):
        await env.c.run_sync()
    assert "gen/api.py" in env.graph.records
    assert "gen/api.py" not in env.repo.meta().get("excludedFiles", {}), "unknown is not confirmed: nothing is reported until a sync can list"


async def test_a_file_from_an_older_checkpoint_stays_unknown_through_an_unchanged_outage_sync_until_a_sync_can_list(env):
    """A file left out by its content (not by a path rule) is classified only when it is new or changed, so a fresh connector instance's unchanged
    listing-less sync classifies nothing and must not turn the unknown state into "nothing is unconfirmed"."""
    push(env.repo, **{"a.py": "x = 1\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    # Its content turns generated while an unrelated rule change resets the file list, so only the prune with a listing can retire its record.
    push(env.repo, **{"a.py": GENERATED, ".gitattributes": "docs/** linguist-generated\n"})
    with _no_listing(env):
        await env.c.run_sync()
    assert "a.py" in env.graph.records and "a.py" not in env.repo.meta().get("excludedFiles", {})
    env.c.record_sync_point.doc.pop("unconfirmed")  # what the sync point of the previous release holds
    env.c._excluded.clear()  # a fresh connector instance
    with _no_listing(env):
        await env.c.run_sync()  # unchanged: nothing is classified, nothing is reconciled
    env.c._excluded.clear()
    push(env.repo, **{"a.py": GENERATED + "y = 2\n"})  # its generated content changes during the next outage
    with _no_listing(env):
        await env.c.run_sync()
    assert "a.py" in env.graph.records
    assert "a.py" not in env.repo.meta().get("excludedFiles", {}), "nothing has ruled out its record, so it is not reported"
    await env.c.run_sync()  # a sync that can list prunes it, and only then it is reported
    assert "a.py" not in env.graph.records and env.repo.meta()["excludedFiles"] == {"a.py": "generated"}


async def test_a_file_the_old_release_withheld_is_reported_by_the_first_sync_that_can_list_after_the_upgrade(env):
    """No sync point of the old release holds the marker, so nothing names the file: the rows with no hash are decided again once."""
    await _marked_with_its_record(env)
    with _no_listing(env):
        await env.c.run_sync()
    env.c.record_sync_point.doc.pop("unconfirmed")  # the sync point the old release left
    env.c._excluded.clear()
    await env.c.run_sync()
    assert "gen/api.py" not in env.graph.records
    assert env.repo.meta()["excludedFiles"] == {"gen/api.py": "gitattributes"}


async def test_an_unchanged_file_left_out_by_its_content_is_reported_when_the_listing_recovers_after_an_unknown_state(env):
    push(env.repo, **{"a.py": "x = 1\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    push(env.repo, **{"a.py": GENERATED, ".gitattributes": "docs/** linguist-generated\n"})
    with _no_listing(env):
        await env.c.run_sync()
    env.c.record_sync_point.doc.pop("unconfirmed")
    env.c._excluded.clear()
    with _no_listing(env):
        await env.c.run_sync()  # still unknown
    env.c._excluded.clear()
    await env.c.run_sync()  # the listing is back: the file is decided again, its record pruned, the exclusion reported and kept
    assert "a.py" not in env.graph.records and env.repo.meta()["excludedFiles"] == {"a.py": "generated"}
    env.c._excluded.clear()
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}, "later unchanged syncs keep reporting it"


async def test_a_record_held_because_its_file_cannot_be_read_is_not_reported_left_out_and_stays_unconfirmed(env):
    push(env.repo, **{"a.py": "x = 1\n", "app.py": "a = 1\n"})
    await env.c.run_sync()
    push(env.repo, **{"a.py": GENERATED, ".gitattributes": "docs/** linguist-generated\n"})
    with _no_listing(env):
        await env.c.run_sync()  # hashless row, record kept, marker names a.py
    env.c._excluded.clear()
    push(env.repo, **{"a.py": GENERATED + "y = 2\n"})
    with patch.object(env.c, "_inspect", side_effect=OSError("unreadable")):
        await env.c.run_sync()  # the listing works; the file cannot be read, so its record is kept on purpose
    assert "a.py" in env.graph.records and "a.py" not in env.repo.meta().get("excludedFiles", {})
    assert "a.py" in json.loads(env.c.record_sync_point.doc["unconfirmed"]), "its record is not ruled out, so it stays unconfirmed"
    await env.c.run_sync()
    assert "a.py" not in env.graph.records and env.repo.meta()["excludedFiles"] == {"a.py": "generated"}


async def test_a_settled_left_out_report_survives_a_sync_that_cannot_read_the_changed_file(env):
    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"} and "a.py" not in env.graph.records  # settled: no record, reported
    push(env.repo, **{"a.py": GENERATED + "y = 2\n"})  # its bytes change, and the read of it fails
    with patch.object(env.c, "_inspect", side_effect=OSError("unreadable")):
        await env.c.run_sync()
    assert env.repo.meta().get("excludedFiles") == {"a.py": "generated"}, "it has no record to keep: the report stays"
    assert "a.py" not in json.loads(env.c.record_sync_point.doc["unconfirmed"])


async def test_a_settled_left_out_report_survives_an_unreadable_file_when_the_sync_point_is_an_older_one(env):
    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}
    env.c.record_sync_point.doc.pop("unconfirmed", None)  # a sync point from before the marker: its hashless rows are decided again
    with patch.object(env.c, "_inspect", side_effect=OSError("unreadable")):
        await env.c.run_sync()  # the listing works, and the read of the file fails: the row that was dropped to be decided again is put back
    assert env.repo.meta().get("excludedFiles") == {"a.py": "generated"}
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"} and "a.py" not in env.graph.records


async def test_a_settled_left_out_report_survives_a_head_that_cannot_be_read(env):
    from app.connectors.sources.local_folder.connector import HeadUnreadable

    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}
    push(env.repo, **{"a.py": GENERATED + "y = 2\n"})  # changed bytes: read, and then its head cannot be read to classify it
    with patch.object(type(env.c), "_file_record", side_effect=HeadUnreadable("head")):
        await env.c.run_sync()
    assert env.repo.meta().get("excludedFiles") == {"a.py": "generated"}, "the file is not live: its report is not removed while it is undecided"


async def test_a_left_out_row_is_decided_again_once_after_an_unknown_state_and_then_not_on_every_sync(env):
    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}
    seen: list[str] = []
    real = type(env.c)._inspect

    def counting(self, entry):
        seen.append(entry.rel)
        return real(self, entry)

    with patch.object(type(env.c), "_inspect", counting):
        await env.c.run_sync()
        assert "a.py" not in seen, "a settled left-out file is not read again by a sync that can list"
        env.c.record_sync_point.doc.pop("unconfirmed", None)  # a sync point from before the marker: its hashless rows are decided again
        await env.c.run_sync()
        assert seen.count("a.py") == 1, "decided again, once"
        await env.c.run_sync()
        await env.c.run_sync()
    assert seen.count("a.py") == 1, "and not on every sync after it"
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}


async def test_a_row_dropped_to_be_decided_again_is_decided_by_the_next_sync_after_a_failed_read(env):
    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}
    env.c.record_sync_point.doc.pop("unconfirmed", None)  # an older sync point: the row is dropped to be decided again
    with patch.object(env.c, "_inspect", side_effect=OSError("unreadable")):
        await env.c.run_sync()  # the read fails: the report stays
    assert env.repo.meta().get("excludedFiles") == {"a.py": "generated"}
    seen: list[str] = []
    real = type(env.c)._inspect

    def counting(self, entry):
        seen.append(entry.rel)
        return real(self, entry)

    with patch.object(type(env.c), "_inspect", counting):
        await env.c.run_sync()
    assert "a.py" in seen, "the restored row's old stamp must not satisfy the unchanged check: the file is read and decided now"
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}, "with its real reason, not the placeholder"


async def test_a_head_that_cannot_be_read_after_an_upgrade_keeps_the_dropped_row_and_its_report(env):
    from app.connectors.sources.local_folder.connector import HeadUnreadable

    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"}
    env.c.record_sync_point.doc.pop("unconfirmed", None)  # an older sync point: the hashless row is dropped to be decided again, the file is unchanged
    with patch.object(type(env.c), "_file_record", side_effect=HeadUnreadable("head")):
        await env.c.run_sync()  # its head cannot be read: undecided, so the row (and the report) must not be lost
    assert env.repo.meta().get("excludedFiles") == {"a.py": "generated"}
    await env.c.run_sync()  # and the next sync decides it
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"} and "a.py" not in env.graph.records


async def test_a_stale_record_whose_head_cannot_be_read_on_the_upgrade_sync_is_decided_by_a_later_sync_after_a_restart(env):
    import uuid

    from app.connectors.sources.local_folder.connector import HeadUnreadable

    push(env.repo, **{"a.py": GENERATED, "app.py": "a = 1\n"})
    await env.c.run_sync()
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"} and "a.py" not in env.graph.records
    source = env.graph.records["app.py"]
    env.graph.records["a.py"] = source.model_copy(update={"external_record_id": "a.py", "id": str(uuid.uuid4()), "record_name": "a.py"})
    env.c.record_sync_point.doc.pop("unconfirmed", None)  # an older sync point, from a release that left the record behind
    env.c._excluded = {}  # a restarted instance remembers nothing
    with patch.object(type(env.c), "_file_record", side_effect=HeadUnreadable("head")):
        await env.c.run_sync()  # undecided: the row must come back with a stamp that does not read as "unchanged"
    seen: list[str] = []
    real = type(env.c)._inspect

    def counting(self, entry):
        seen.append(entry.rel)
        return real(self, entry)

    with patch.object(type(env.c), "_inspect", counting):
        await env.c.run_sync()
        await env.c.run_sync()
    assert "a.py" in seen, "the file was never read again: it stays undecided for good"
    assert env.repo.meta()["excludedFiles"] == {"a.py": "generated"} and "a.py" not in env.graph.records, "with its real reason, and its stale record pruned"


def test_the_unknown_marker_entry_is_not_a_path_a_repository_can_hold():
    from app.connectors.sources.local_folder.connector import UNKNOWN
    from app.connectors.sources.local_repo.store import StoreError, clean_path

    with pytest.raises(StoreError):
        clean_path(UNKNOWN)


async def test_marking_while_the_store_cannot_list_deletes_nothing_until_a_later_sync_can(env):
    # New rules reset the file list, so only the prune of unseen records removes the marked ones; it needs the stored listing.
    push(env.repo, **{"gen/api.py": "def f():\n    return 1\n", "src/app.py": "x = 1\n"})
    await env.c.run_sync()
    push(env.repo, **{".gitattributes": "gen/** linguist-generated\n"})
    with patch.object(env.c, "_stored_ids", AsyncMock(return_value=None)):
        await env.c.run_sync()
    assert "gen/api.py" in env.graph.records and env.graph.deleted == []
    assert "gen/api.py" not in env.repo.meta().get("excludedFiles", {}), "a file that still has a record is not reported as left out"
    await env.c.run_sync()
    assert "gen/api.py" not in env.graph.records and "gen/api.py" in env.graph.deleted
    assert env.repo.meta()["excludedFiles"] == {"gen/api.py": "gitattributes"}


async def test_an_unreadable_gitattributes_fails_the_sync_deletes_nothing_and_releases_the_generation(env):
    from app.connectors.sources.local_repo import code_rule

    push(env.repo, **{".gitattributes": GITATTRIBUTES, **LINGUIST_FILES})
    await env.c.run_sync()
    with patch.object(code_rule, "read_linguist", MagicMock(side_effect=PermissionError("denied"))), pytest.raises(PermissionError):
        await env.c.run_sync()
    assert env.graph.deleted == [] and "src/app.py" in env.graph.records
    assert list((env.repo.dir / "readers").iterdir()) == []


async def test_a_generated_source_file_that_is_deleted_in_the_next_commit_does_not_stop_the_sync(env):
    # api.proto has no grammar, so it is stored as a plain file; the next sync looks at it again to see if the code rule now keeps it, but it is gone.
    push(env.repo, **{"api.proto": '// @generated\nsyntax = "proto3";\n', "keep.py": "k = 1\n"})
    await env.c.run_sync()
    assert "api.proto" in env.graph.records
    env.repo.diff([], False, ["api.proto"])
    env.repo.commit()
    await env.c.run_sync()  # must not raise HeadUnreadable out of the candidate scan
    assert "api.proto" not in env.graph.records and "keep.py" in env.graph.records


async def test_a_file_whose_head_cannot_be_read_is_pending_not_a_failure_of_the_reader_check(env):
    from app.connectors.sources.local_folder.connector import HeadUnreadable
    from app.connectors.sources.local_folder.scan import Entry

    def unreadable(*_a, **_k):
        raise HeadUnreadable("a.proto: its head could not be read")

    with patch.object(env.c, "_file_record", unreadable):
        assert await env.c._reader_changed(Entry("a.proto", 0, 0), "x", ("file", "text/plain"), False) is True


async def test_a_csv_the_store_accepts_above_the_folder_default_is_read_by_the_sync(env):
    big = "a,b\n" + "1,2\n" * (1_700_000)  # about 6.5 MiB: under the store's bound for structured data, over the Folder's 5 MiB
    assert len(big) > 5 * 1024 * 1024
    stored, rejected = env.repo.store([{"path": "data.csv", "sha256": sha(big), "content": big}])
    assert stored == ["data.csv"] and rejected == []
    env.repo.commit()
    await env.c.run_sync()
    assert "data.csv" in env.graph.records  # reported stored, so it is not silently dropped by the walk


async def test_a_lower_configured_file_size_limit_still_applies_to_the_repository_walk(tmp_path, monkeypatch):
    monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
    c, graph = connector(extra_sync={"max_file_size_mb": 1})
    repo = store.Repo("org-1", "u1", KEY)
    repo.save_meta(name="x", connectorId="c1")
    text = "a,b\n" + "1,2\n" * 400_000  # about 1.5 MiB
    repo.store([{"path": "data.csv", "sha256": sha(text), "content": text}, {"path": "s.csv", "sha256": sha("a\n"), "content": "a\n"}])
    repo.commit()
    with patch.object(mod, "load_connector_filters", AsyncMock(return_value=(FilterCollection(), FilterCollection()))):
        await c.run_sync()
    assert "s.csv" in graph.records and "data.csv" not in graph.records


async def test_a_sync_whose_pinned_generation_is_gone_fails_and_keeps_every_record(env):
    import shutil

    push(env.repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    await env.c.run_sync()
    assert {"a.py", "b.py"} <= set(env.graph.records)
    push(env.repo, **{"a.py": "a = 2\n"})
    real = env.c._stored_ids

    async def evicted(kinds=None):
        shutil.rmtree(env.c._pinned[0])  # the store let go of the generation this sync pinned (six newer ones, marks left by killed runs)
        return await real(kinds)

    with patch.object(env.c, "_stored_ids", evicted), pytest.raises(scan.PathRefused):
        await env.c.run_sync()  # a missing root is not an empty tree: nothing is reconciled
    assert {"a.py", "b.py"} <= set(env.graph.records)


async def test_a_sync_whose_pinned_generation_goes_during_the_walk_fails_and_keeps_every_record(env):
    import shutil

    push(env.repo, **{"a.py": "a = 1\n", "b.py": "b = 1\n"})
    await env.c.run_sync()
    push(env.repo, **{"a.py": "a = 2\n"})
    real_walk = scan.walk

    def walk_then_evict(*args, **kwargs):
        entries = list(real_walk(*args, **kwargs))
        shutil.rmtree(env.c._pinned[0])  # retired after the first check, while the walk read it
        return entries

    with patch.object(scan, "walk", walk_then_evict), pytest.raises(scan.PathRefused):
        await env.c.run_sync()
    assert {"a.py", "b.py"} <= set(env.graph.records)  # nothing was reconciled against a tree that is gone
