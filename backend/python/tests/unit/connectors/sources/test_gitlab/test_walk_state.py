"""The saved position of a cut-short full sync: what is stored, and when a run may continue from it."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.gitlab import walk_state as ws
from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
from app.modules.parsers.code_parser.path_policy import PathPolicy

pytestmark = pytest.mark.anyio


def state(**kw: object) -> ws.WalkState:
    base = {"sha": "aaa", "source": ws.SOURCE_API, "page": 5, "cursor": "cur", "virgin": True, "policy": "p", "path": "g/p", "branch": "main"}
    return ws.WalkState(**{**base, **kw})


def may(s: ws.WalkState | None, **kw: object) -> bool:
    args = {"source": ws.SOURCE_API, "path": "g/p", "branch": "main", "policy": "p", "head_sha": "aaa"}
    return ws.may_continue(s, **{**args, **kw})


async def test_a_saved_position_reads_back_and_clears() -> None:
    stored: dict = {}

    async def update(key: str, data: dict) -> None:
        stored.update(data)

    sp = MagicMock(update_sync_point=update, read_sync_point=AsyncMock(side_effect=lambda key: dict(stored)))
    await ws.save_walk(sp, 7, state())
    assert all(isinstance(v, (int, str, bool)) for v in stored.values()), "flat scalars only (Neo4j refuses maps and lists)"
    assert stored["keepOnFullSync"] is True, "a platform full sync keeps it"
    assert await ws.read_walk(sp, 7) == state()
    await ws.clear_walk(sp, 7)
    assert await ws.read_walk(sp, 7) is None


@pytest.mark.parametrize("bad", [{"walkPage": -1}, {"walkPage": True}, {"walkPage": "5"}, {"walkSource": "svn"}, {"walkVirgin": "yes"},
                                 {"walkCursor": None}, {"walkV": 3}, {"walkSha": ""}])
async def test_a_position_this_build_does_not_understand_is_none(bad: dict) -> None:
    good = {"walkV": 2, "walkSha": "aaa", "walkSource": "api", "walkPage": 5, "walkCursor": "c", "walkVirgin": True}
    sp = MagicMock(read_sync_point=AsyncMock(return_value={**good, **bad}))
    assert await ws.read_walk(sp, 1) is None


async def test_a_walk_saved_before_the_fingerprint_knew_about_unread_rules_is_not_continued() -> None:
    """Version 1 fingerprints did not say whether .gitattributes was read: such a walk may have kept an excluded folder."""
    v1 = {"walkV": 1, "walkSha": "aaa", "walkSource": "api", "walkPage": 5, "walkCursor": "c", "walkVirgin": True}
    sp = MagicMock(read_sync_point=AsyncMock(return_value=v1))
    assert await ws.read_walk(sp, 1) is None


async def test_an_unreadable_keep_point_raises() -> None:
    with pytest.raises(RuntimeError):
        await ws.read_walk(MagicMock(read_sync_point=AsyncMock(side_effect=RuntimeError("down"))), 1)


def test_an_api_walk_continues_at_its_own_commit_when_the_head_moved() -> None:
    assert may(state(), head_sha="bbb")


@pytest.mark.parametrize("change", [{"path": "g/renamed"}, {"branch": "dev"}, {"policy": "other"}, {"source": ws.SOURCE_GIT}])
def test_a_position_from_other_rules_or_another_source_is_not_continued(change: dict) -> None:
    assert not may(state(), **change)


def test_an_api_walk_that_began_with_records_stored_is_not_continued() -> None:
    assert not may(state(virgin=False))


def test_a_git_walk_continues_when_the_head_moved() -> None:
    git = state(source=ws.SOURCE_GIT, virgin=False)
    assert may(git, source=ws.SOURCE_GIT)
    assert may(git, source=ws.SOURCE_GIT, head_sha="bbb")


def test_nothing_saved_is_nothing_to_continue() -> None:
    assert not may(None)


def test_the_fingerprint_follows_every_rule_that_decides_what_is_kept() -> None:
    plain = ws.policy_fingerprint(PathPolicy(), 1)
    assert plain == ws.policy_fingerprint(PathPolicy(), 1)
    assert plain != ws.policy_fingerprint(PathPolicy(), 2), "the Exclude meaning"
    assert plain != ws.policy_fingerprint(PathPolicy(exclude_globs=["docs/**"]), 1), "an Exclude entry"
    linguist = parse_linguist_exclusions("gen/** linguist-generated\n")
    assert plain != ws.policy_fingerprint(PathPolicy(linguist=linguist), 1), ".gitattributes"


def test_a_walk_saved_while_gitattributes_was_unreadable_is_not_continued_once_it_reads() -> None:
    """Unknown rules keep every folder, and an absent file keeps only what the folder rules keep: not the same decisions."""
    absent = ws.policy_fingerprint(PathPolicy(), 1)
    unknown = ws.policy_fingerprint(PathPolicy(), 1, rules_known=False)
    assert unknown != absent
    assert absent == ws.policy_fingerprint(PathPolicy(), 1, rules_known=True), "known rules keep the digest they had"
    assert not may(state(policy=unknown), policy=absent)


async def test_the_walk_fingerprint_says_whether_the_rules_were_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.sources.gitlab import repos as repos_module

    from .conftest import make_mock_connector

    seen: list[bool] = []

    def fingerprint(_policy: object, _meaning: object, *, rules_known: bool = True) -> str:
        seen.append(rules_known)
        raise LookupError("stop here")

    monkeypatch.setattr(repos_module, "policy_fingerprint", fingerprint)
    repos = repos_module.ReposSync(make_mock_connector())
    repos._policy, repos._rules_known = PathPolicy(), False
    with pytest.raises(LookupError):
        await repos._walk_with_resume(7, "g/p", "main", "a" * 40, None)
    assert seen == [False]


def test_an_include_edit_changes_the_fingerprint_so_a_saved_walk_restarts() -> None:
    # A walk resumed under a wider Include would never write the newly selected paths before its cursor.
    plain = ws.policy_fingerprint(PathPolicy(), 1)
    docs = ws.policy_fingerprint(PathPolicy(include_specs=("docs",)), 1)
    assert docs != plain
    assert docs != ws.policy_fingerprint(PathPolicy(include_specs=("docs", "src")), 1)
    assert docs == ws.policy_fingerprint(PathPolicy(include_specs=("docs",)), 1)
    assert not ws.may_continue(
        state(policy=docs), source=ws.SOURCE_API, path="g/p", branch="main",
        policy=ws.policy_fingerprint(PathPolicy(include_specs=("docs", "src")), 1), head_sha="aaa",
    )


def test_the_limits_come_from_the_environment_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ws.WalkLimits.from_env().api_pages == ws.DEFAULT_API_PAGES_PER_RUN
    monkeypatch.setenv(ws.PAGES_PER_RUN_ENV, "3")
    monkeypatch.setenv(ws.BUDGET_ENV, "0")
    monkeypatch.setenv(ws.SAVE_EVERY_ENV, "junk")
    limits = ws.WalkLimits.from_env()
    assert (limits.api_pages, limits.budget_s, limits.save_every) == (3, 0.0, ws.DEFAULT_SAVE_EVERY_PAGES)


@pytest.mark.parametrize("value", ["inf", "1e999", "nan", "-inf"])
def test_a_limit_that_is_not_a_finite_number_is_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for name in (ws.PAGES_PER_RUN_ENV, ws.BUDGET_ENV, ws.SAVE_EVERY_ENV):
        monkeypatch.setenv(name, value)
    limits = ws.WalkLimits.from_env()
    assert (limits.api_pages, limits.budget_s, limits.save_every) == (
        ws.DEFAULT_API_PAGES_PER_RUN, ws.DEFAULT_BUDGET_S, ws.DEFAULT_SAVE_EVERY_PAGES,
    )


# ---------------------------------------------------------------------------------------------------- git cursor in tree order


class _Item:
    def __init__(self, path: str, kind: str) -> None:
        self.path, self.kind = path, kind


class _Listing:
    head_sha = "bbb"

    def __init__(self, *entries: tuple[str, str]) -> None:
        self.items = [_Item(*e) for e in entries]


def _walk_at(cursor: str, *, sha: str = "aaa", page: int = 1) -> ws.WalkState:
    return ws.WalkState(sha, ws.SOURCE_GIT, page, cursor, False, "p", "g/p", "main")


def test_a_folder_sorts_as_its_name_with_a_slash_like_git_does() -> None:
    from app.connectors.sources.gitlab.repos import _entry_key
    tree_order = [("a.b", "blob"), ("a", "tree"), ("a/x", "blob"), ("a0", "blob")]
    keys = [_entry_key(_Item(*e)) for e in tree_order]
    assert keys == sorted(keys) == ["a.b", "a/", "a/x", "a0"]


def test_a_moved_walk_goes_on_after_the_cursor_even_when_that_path_is_gone() -> None:
    from app.connectors.sources.gitlab.repos import _git_resume_offset
    listing = _Listing(("a", "tree"), ("a/x", "blob"), ("c", "blob"), ("d", "blob"))
    assert _git_resume_offset(listing, _walk_at("b"), moved=True) == 2
    assert _git_resume_offset(listing, _walk_at("a/"), moved=True) == 1, "a cursor at a folder: its files are still to do"
    assert _git_resume_offset(listing, _walk_at("zzz"), moved=True) == 4


def test_a_moved_walk_whose_names_do_not_sort_in_listing_order_starts_again() -> None:
    """git lists by bytes; a name that is not valid UTF-8 (``\\udcff`` for byte 0xFF) sorts before ``\\ue000`` as text, after it as bytes."""
    from app.connectors.sources.gitlab.repos import _git_resume_offset
    listing = _Listing(("a", "blob"), ("", "blob"), ("\udcff", "blob"), ("z", "blob"))
    assert _git_resume_offset(listing, _walk_at("\ue000"), moved=True) is None, "a search of these keys would skip the last two files"


def test_an_unmoved_walk_needs_its_cursor_in_the_listing_and_a_page_count_that_fits() -> None:
    from app.connectors.sources.gitlab.repos import PAGE_SIZE, _git_resume_offset
    entries = [(f"f{i:05d}", "blob") for i in range(PAGE_SIZE + 10)]
    listing = _Listing(*entries)
    assert _git_resume_offset(listing, _walk_at(f"f{PAGE_SIZE - 1:05d}", page=1), moved=False) == PAGE_SIZE
    assert _git_resume_offset(listing, _walk_at(f"f{PAGE_SIZE - 1:05d}", page=2), moved=False) is None, "a lying page count"
    assert _git_resume_offset(listing, _walk_at("nope", page=1), moved=False) is None, "a path that is not there"
