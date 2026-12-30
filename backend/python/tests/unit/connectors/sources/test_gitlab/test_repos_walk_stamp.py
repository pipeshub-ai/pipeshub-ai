"""CG12 on GitLab: the walk stamp (``walkedRules``) forces one full walk after a rules change and is written only after a
complete walk; nested `.gitattributes` come from the git listing; generated files under tests follow the test switch."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.sources.gitlab.code_scheme import (
    FIELD_WALKED_RULES,
    code_scheme_key,
)
from app.connectors.sources.gitlab.repos import ReposSync
from app.modules.parsers.code_parser.gitattributes import MAX_NESTED_GITATTRIBUTES
from app.modules.parsers.code_parser.path_policy import (
    BUILTIN_RULES_VERSION,
    PathPolicy,
)
from tests.unit.connectors.sources.test_gitlab.conftest import make_mock_connector

pytestmark = pytest.mark.asyncio
_PROJECT_ID = 10


def _sync(scheme: object) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    if isinstance(scheme, Exception):
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=scheme)
    else:
        c.record_sync_point.read_sync_point = AsyncMock(side_effect=lambda key: scheme if key == code_scheme_key(_PROJECT_ID) else None)
    return c, ReposSync(c)


@pytest.mark.parametrize(("scheme", "generated_ok", "current"), [
    (None, False, False),                                                    # an upgrade: never stamped
    ({FIELD_WALKED_RULES: f"{BUILTIN_RULES_VERSION}:g0"}, False, True),
    ({FIELD_WALKED_RULES: f"{BUILTIN_RULES_VERSION}:g0"}, True, False),      # the switch was turned on
    ({FIELD_WALKED_RULES: f"{BUILTIN_RULES_VERSION - 1}:g0"}, False, False),
    (RuntimeError("store down"), False, False),                              # unknown is walked, never trusted
])
async def test_the_stamp_is_current_only_when_it_names_this_run_s_rules(scheme: object, generated_ok: bool, current: bool) -> None:
    _c, sync = _sync(scheme)
    sync._policy = PathPolicy(generated_ok=generated_ok)
    assert await sync._walked_rules_current(_PROJECT_ID) is current


def _scheme_writes(c: MagicMock) -> list[dict]:
    return [k.args[1] for k in c.record_sync_point.update_sync_point.call_args_list if k.args[0] == code_scheme_key(_PROJECT_ID)]


async def test_the_checkpoint_after_a_stale_run_stamps_the_key_once() -> None:
    c, sync = _sync(None)
    sync._policy = PathPolicy(generated_ok=True)
    sync._rules_stale.add(_PROJECT_ID)
    await sync._update_code_repo_checkpoint(_PROJECT_ID, "a" * 40, "ns/project", "main")
    assert any(w.get(FIELD_WALKED_RULES) == f"{BUILTIN_RULES_VERSION}:g1" for w in _scheme_writes(c))
    c.record_sync_point.update_sync_point.reset_mock()
    await sync._update_code_repo_checkpoint(_PROJECT_ID, "b" * 40, "ns/project", "main")
    assert not any(FIELD_WALKED_RULES in w for w in _scheme_writes(c))


async def test_a_current_run_writes_no_stamp() -> None:
    c, sync = _sync(None)
    await sync._update_code_repo_checkpoint(_PROJECT_ID, "a" * 40, "ns/project", "main")
    assert not any(FIELD_WALKED_RULES in w for w in _scheme_writes(c))


# --- nested .gitattributes from the git listing ---------------------------------------------------------------------------

def _entry(path: str, sha: str) -> SimpleNamespace:
    return SimpleNamespace(path=path.encode(), sha=sha.encode(), kind=b"blob")


def _session(paths: dict[str, bytes | None]) -> tuple[ReposSync, MagicMock]:
    _c, sync = _sync(None)
    session = MagicMock()
    session.entries = AsyncMock(return_value=[_entry(p, f"sha-{p}") for p in paths])
    sync.git = MagicMock()
    sync.git.read_gitattributes = AsyncMock(side_effect=lambda _s, sha, _p: paths[sha.removeprefix("sha-")])
    return sync, session


async def test_the_nested_rules_of_the_listing_are_merged_after_the_root() -> None:
    sync, session = _session({
        ".gitattributes": b"*.ts linguist-generated\n",
        "web/.gitattributes": b"*.ts -linguist-generated\n",
        "web/app.ts": b"",
    })
    read = await sync._gitattributes_from_git(session, "ns/project")
    assert read.state == "rules"
    assert read.nested.generated("lib/x.ts") and read.nested.unset_generated("web/x.ts")
    assert read.rules.generated("web/x.ts")  # the root's alone: what a connector with the switch off judges by (OQ-12 (b))


async def test_nested_rules_alone_are_rules() -> None:
    sync, session = _session({"proto/.gitattributes": b"*.pb.go linguist-generated\n"})
    read = await sync._gitattributes_from_git(session, "ns/project")
    assert read.state == "rules" and read.nested.generated("proto/x/user.pb.go") and not read.rules.generated("proto/x/user.pb.go")


async def test_past_the_cap_the_rules_are_still_known() -> None:
    paths = {f"d{i:03d}/.gitattributes": b"*.ts linguist-generated\n" for i in range(MAX_NESTED_GITATTRIBUTES + 1)}
    sync, session = _session(paths)
    read = await sync._gitattributes_from_git(session, "ns/project")
    assert read is not None and read.state == "rules"
    assert sync.git.read_gitattributes.await_count == MAX_NESTED_GITATTRIBUTES


async def test_a_nested_file_whose_bytes_cannot_be_had_defers() -> None:
    sync, session = _session({"web/.gitattributes": None})
    assert await sync._gitattributes_from_git(session, "ns/project") is None


# --- the record's role (M21) --------------------------------------------------------------------------------------------------

def _blob(path: str) -> dict:
    wp = f"/ns/project/-/blob/HEAD/{path}"
    return {"path": path, "name": path.rsplit("/", 1)[-1], "sha": "s1", "webPath": wp, "webUrl": f"https://gitlab.com{wp}"}


@pytest.mark.parametrize(("tests_on", "off"), [(False, True), (True, False)])
async def test_a_generated_file_under_tests_follows_the_test_switch(tests_on: bool, off: bool) -> None:
    _c, sync = _sync(None)
    sync._policy = PathPolicy(generated_ok=True)
    sync._process_records = AsyncMock()
    sync._test_files_indexing_enabled = MagicMock(return_value=tests_on)
    await sync.build_code_file_records([_blob("tests/fixtures/generated/x_pb2.py")], _PROJECT_ID, "ns/project")
    [update] = sync._process_records.call_args.args[0]
    assert update.record.file_role == "generated"
    assert (update.record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value) is off


# --- OQ-12 interim (b): with the switch off nested rules only hold back new records ---------------------------------------

async def test_with_the_switch_off_a_nested_mark_holds_back_only_code_files_not_yet_stored() -> None:
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions

    c, sync = _sync(None)
    sync._policy = PathPolicy()  # the root's rules: what a walk keeps, so nothing under a nested mark is pruned
    sync._new_only = PathPolicy(linguist=parse_linguist_exclusions("ext/** linguist-vendored\n"))
    captured = sync._process_records
    sync._process_records = AsyncMock()
    await sync.build_code_file_records([_blob("ext/old.go"), _blob("ext/new.go"), _blob("src/a.go")], _PROJECT_ID, "ns/project")
    updates = sync._process_records.call_args.args[0]
    by_path = {u.record.file_path: u.record.external_record_id for u in updates}
    c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={by_path["ext/old.go"]: MagicMock()})
    sync._process_records = captured
    assert await sync._process_records(updates)
    [batch] = c.data_entities_processor.on_new_records.call_args.args
    assert {r.file_path for r, _ in batch} == {"ext/old.go", "src/a.go"}


# --- a changed nested .gitattributes walks the project once ---------------------------------------------------------------

def test_the_nested_digest_is_empty_without_nested_rules_and_follows_their_text() -> None:
    from app.connectors.sources.gitlab.repos import _nested_digest
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions

    assert _nested_digest(None) == ""
    one = _nested_digest(parse_linguist_exclusions("*.ts linguist-generated\n", "web"))
    assert one and one == _nested_digest(parse_linguist_exclusions("*.ts linguist-generated\n", "web"))
    assert one != _nested_digest(parse_linguist_exclusions("*.ts linguist-vendored\n", "web"))


@pytest.mark.parametrize(("stored", "digest", "current"), [
    (None, "", True),                                  # never stamped, no nested files: no walk for a project without them
    ({"walkedNested": "abc"}, "abc", True),
    ({"walkedNested": "abc"}, "def", False),           # a nested file changed
    ({"walkedNested": "abc"}, "", False),              # the last one was removed
    (RuntimeError("store down"), "", False),           # unknown is walked, never trusted
])
async def test_the_nested_stamp_is_current_only_for_the_rules_the_last_walk_read(stored: object, digest: str, current: bool) -> None:
    _c, sync = _sync(stored)
    assert await sync._walked_nested_current(_PROJECT_ID, digest) is current


async def test_a_stale_run_stamps_the_nested_rules_its_listing_read() -> None:
    c, sync = _sync(None)
    sync._rules_stale.add(_PROJECT_ID)
    sync._nested_now[_PROJECT_ID] = "abc"
    await sync._update_code_repo_checkpoint(_PROJECT_ID, "a" * 40, "ns/project", "main")
    assert any(w.get("walkedNested") == "abc" and FIELD_WALKED_RULES in w for w in _scheme_writes(c))


async def test_with_the_switch_off_a_rename_of_a_file_never_stored_into_a_held_back_path_adds_nothing() -> None:
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions

    c, sync = _sync(None)
    sync._policy = PathPolicy()
    sync._new_only = PathPolicy(linguist=parse_linguist_exclusions("ext/** linguist-vendored\n"))
    sync._ensure_folder_records_for_paths = AsyncMock(return_value=True)
    old_kept = "/ns/project/-/blob/HEAD/src/kept.go"
    c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={old_kept: MagicMock()})
    renames = [("src/old.go", "ext/new.go"), ("src/kept.go", "ext/kept.go"), ("src/a.go", "src/b.go")]
    known = {new: "s1" for _old, new in renames}
    assert await sync._apply_code_renames(_PROJECT_ID, "ns/project", renames, known=known)
    [moves] = c.data_entities_processor.on_records_moved.call_args.args
    assert [r.file_path for _old, r, _ in moves] == ["ext/kept.go", "src/b.go"]


async def test_a_project_still_stale_after_a_cut_walk_walks_again_while_its_nested_rules_are_unstamped() -> None:
    """A walk for a nested change that did not complete leaves the project stale: the next run walks again, not a diff."""
    from app.connectors.sources.gitlab.git_sync import GitReady
    from app.connectors.sources.gitlab.repos import LinguistRead, WalkOutcome
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
    from tests.unit.connectors.sources.test_gitlab.conftest import branch_res

    c, sync = _sync({"walkedNested": "old-digest"})
    c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
    sync._walked_rules_current = AsyncMock(return_value=True)
    sync._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", "ns/project", "main"))
    sync._get_code_sync_point = AsyncMock(return_value={})
    sync._open_git = AsyncMock(return_value=GitReady(session=MagicMock()))
    nested = parse_linguist_exclusions("*.ts linguist-generated\n", "web")
    sync._gitattributes_from_git = AsyncMock(return_value=LinguistRead("rules", nested=nested))
    sync.git = MagicMock(listed_ok=AsyncMock())
    sync._walk_with_resume = AsyncMock(return_value=(WalkOutcome.CUT, "new-sha"))
    sync._sync_repo_incremental = AsyncMock(return_value=True)
    sync._rules_stale.add(_PROJECT_ID)  # left by the earlier run's cut walk
    await sync.run(_PROJECT_ID, "ns/project", "main")
    sync._walk_with_resume.assert_awaited_once()
    sync._sync_repo_incremental.assert_not_awaited()


async def test_an_api_run_after_a_cut_git_walk_never_stamps_the_cut_walk_s_nested_rules() -> None:
    """The API path reads no nested rules: a cut git walk's digest must stay unstamped, so the next git run still walks."""
    from app.connectors.sources.gitlab.repos import LinguistRead
    from tests.unit.connectors.sources.test_gitlab.conftest import branch_res

    c, sync = _sync({"walkedNested": "old-digest"})
    c.runtime.ds_call = AsyncMock(return_value=branch_res("new-sha"))
    sync._walked_rules_current = AsyncMock(return_value=True)
    sync._get_code_repo_checkpoint = AsyncMock(return_value=("old-sha", "ns/project", "main"))
    sync._get_code_sync_point = AsyncMock(return_value={"idScheme": "x"})
    sync._stored_code_has_encoded_ids = AsyncMock(return_value=False)
    sync._stamp_code_id_scheme = AsyncMock()
    sync._open_git = AsyncMock(return_value=SimpleNamespace(cause="git_off", lasting=False))
    sync._load_linguist_exclusions = AsyncMock(return_value=LinguistRead("rules"))
    sync._walk_with_resume = AsyncMock()

    async def incremental(*_a: object, **_k: object) -> bool:
        await sync._update_code_repo_checkpoint(_PROJECT_ID, "new-sha", "ns/project", "main")
        return True

    sync._sync_repo_incremental = AsyncMock(side_effect=incremental)
    sync._rules_stale.add(_PROJECT_ID)  # left by the earlier run's cut git walk
    sync._nested_now[_PROJECT_ID] = "new-digest"
    await sync.run(_PROJECT_ID, "ns/project", "main")
    sync._sync_repo_incremental.assert_awaited_once()
    assert not any("walkedNested" in w for w in _scheme_writes(c))


async def test_with_the_switch_off_a_saved_walk_resumes_only_under_the_same_nested_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.gitlab import repos as gl_repos
    from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions

    seen: list[str] = []

    def stop(state, **kw):  # noqa: ANN202
        seen.append(kw["policy"])
        raise RuntimeError("stop here")

    monkeypatch.setattr(gl_repos, "read_walk", AsyncMock(return_value=None))
    monkeypatch.setattr(gl_repos, "may_continue", stop)
    _c, sync = _sync(None)
    sync._policy = PathPolicy()
    sync._rules_known = True
    for nested in (None, "ext/** linguist-vendored\n", "ext/** -linguist-vendored\n"):
        sync._new_only = None if nested is None else PathPolicy(linguist=parse_linguist_exclusions(nested))
        with pytest.raises(RuntimeError):
            await sync._walk_with_resume(_PROJECT_ID, "ns/project", "main", "sha", None)
    plain = gl_repos.policy_fingerprint(sync._policy, gl_repos.EXCLUDE_MEANING_VERSION, rules_known=True)
    assert seen[0] == plain  # no nested rules: a walk saved before this change still resumes
    assert len(set(seen)) == 3
