"""Pinned revisions: the commit a repository syncs, and the proof that a pinned commit belongs to the repository.

The containment rule is "the sha is an ancestor of the repository's ref": ``compare/{sha}...{tip}`` is ``ahead`` or
``identical``. A commit that exists only in a fork (a child of the tip) is ``behind`` and is refused although
``commits/{sha}`` answers for it; verified live on GitHub.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.connectors.core.registry.code_repo_entries import parse_pin_entry
from app.connectors.sources.github_teams.pins import PinError, PinResolver
from tests.support.fake_github_git import FakeGitRepo
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
)

pytestmark = pytest.mark.anyio


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _world() -> tuple[FakeGitRepo, PinResolver]:
    git = FakeGitRepo()
    git.commit("a" * 40)
    git.commit("b" * 40, "a" * 40)  # main tip
    git.commit("c" * 40, "b" * 40)  # child of the tip, force-pushed away (still in the object store)
    git.commit("d" * 40, "b" * 40)  # child of the tip that exists only in a fork
    git.commit("e" * 40, "a" * 40)  # on a deleted branch: a sibling of the tip
    git.commit("f" * 40, "a" * 40)  # reachable from a release branch only
    git.refs["heads/main"] = ("commit", "b" * 40)
    git.refs["heads/release/1"] = ("commit", "f" * 40)
    git.refs["tags/v1"] = ("commit", "a" * 40)
    git.refs["tags/v2"] = ("tag", "T" * 40)  # annotated
    git.tag_objects["T" * 40] = ("tag", "U" * 40)  # nested annotated
    git.tag_objects["U" * 40] = ("commit", "b" * 40)
    git.refs["tags/tree-tag"] = ("tag", "V" * 40)
    git.tag_objects["V" * 40] = ("tree", "9" * 40)
    git.refs["tags/release/1.0"] = ("commit", "a" * 40)
    git.refs["tags/20231101"] = ("commit", "a" * 40)
    git.refs["tags/deadbeef"] = ("commit", "b" * 40)
    c = make_mock_connector()
    git.wire(c)
    return git, PinResolver(c)


def _pin(text: str) -> object:
    return parse_pin_entry(text)


async def _resolve(resolver: PinResolver, text: str, **kw: object) -> object:
    return await resolver.resolve(make_repo(default_branch="main"), parse_pin_entry(text), **kw)  # type: ignore[arg-type]


class TestARenamedDefaultBranch:
    async def test_a_commit_pin_with_no_branch_follows_the_default_branch_after_a_rename(self) -> None:
        git, resolver = _world()
        git.refs["heads/trunk"] = git.refs.pop("heads/main")  # master to main, here main to trunk
        entry = parse_pin_entry(f"acme/widgets@{'a' * 40}")  # saved with no ref
        target = await resolver.resolve(make_repo(default_branch="trunk"), entry)
        assert target.sha == "a" * 40 and target.ref == "refs/heads/trunk"


class TestContainment:
    @pytest.mark.parametrize(
        ("name", "sha", "accepted"),
        [
            ("an ancestor of the tip", "a" * 40, True),
            ("the tip", "b" * 40, True),
            ("a child of the tip (force-pushed away)", "c" * 40, False),
            ("a child of the tip that exists only in a fork", "d" * 40, False),
            ("a sibling of the tip (deleted branch)", "e" * 40, False),
        ],
    )
    async def test_only_an_ancestor_of_the_ref_is_accepted(self, name: str, sha: str, accepted: bool) -> None:
        git, resolver = _world()
        # The object store answers for every one of these: commits/{sha} proves nothing.
        assert (await git.get_commit("o", "r", sha)).success
        if accepted:
            target = await _resolve(resolver, f"acme/widgets@{sha}")
            assert target.sha == sha and target.pinned and target.label == f"pin:{sha}"  # type: ignore[attr-defined]
        else:
            with pytest.raises(PinError, match="not an ancestor"):
                await _resolve(resolver, f"acme/widgets@{sha}")

    async def test_a_compare_that_could_not_be_made_is_not_reported_as_a_fork_commit(self) -> None:
        git, resolver = _world()

        async def failing(*_a: object, **_k: object) -> MagicMock:
            return MagicMock(success=False, data=None, error="rate limited", status_code=403)

        resolver.c.data_source.compare_status = failing
        with pytest.raises(PinError, match="could not check") as caught:
            await _resolve(resolver, f"acme/widgets@{'c' * 40}")
        assert "not an ancestor" not in str(caught.value) and "try again" in str(caught.value)

    async def test_the_compare_direction_is_pinned_against_real_ancestry(self) -> None:
        git, _ = _world()
        assert (await git.compare_status("o", "r", "a" * 40, "b" * 40)).data.status == "ahead"  # base is an ancestor of head
        assert (await git.compare_status("o", "r", "c" * 40, "b" * 40)).data.status == "behind"
        assert (await git.compare_status("o", "r", "e" * 40, "b" * 40)).data.status == "diverged"
        assert (await git.compare_status("o", "r", "b" * 40, "b" * 40)).data.status == "identical"

    async def test_a_commit_on_a_release_branch_needs_that_branch_named(self) -> None:
        _, resolver = _world()
        with pytest.raises(PinError):
            await _resolve(resolver, f"acme/widgets@{'f' * 40}")  # not on the default branch
        target = await _resolve(resolver, f"acme/widgets@{'f' * 40}~refs/heads/release/1")
        assert target.sha == "f" * 40  # type: ignore[attr-defined]

    async def test_a_ref_that_is_not_a_branch_or_tag_of_the_repository_cannot_be_used(self) -> None:
        _, resolver = _world()
        with pytest.raises(Exception, match="refs/pull|pull"):
            await _resolve(resolver, f"acme/widgets@{'d' * 40}~refs/pull/7/head")

    async def test_the_proof_is_against_the_resolved_tip_not_the_ref_name(self) -> None:
        git, resolver = _world()
        git.refs["heads/main"] = ("commit", "c" * 40)  # main moves to the child: D is a sibling now, still refused; B is an ancestor
        target = await _resolve(resolver, f"acme/widgets@{'b' * 40}")
        assert target.ref_tip == "c" * 40  # type: ignore[attr-defined]

    async def test_a_remembered_proof_for_an_unmoved_tip_skips_the_compare(self) -> None:
        git, resolver = _world()
        first = await _resolve(resolver, f"acme/widgets@{'a' * 40}")
        assert git.count("compare_status") == 1
        verified = {"sha": first.sha, "ref": first.ref, "tip": first.ref_tip}  # type: ignore[attr-defined]
        await _resolve(resolver, f"acme/widgets@{'a' * 40}", verified=verified)
        assert git.count("compare_status") == 1  # tip unchanged: no second compare
        git.refs["heads/main"] = ("commit", "c" * 40)
        await _resolve(resolver, f"acme/widgets@{'a' * 40}", verified=verified)
        assert git.count("compare_status") == 2  # tip moved: proven again

    async def test_a_branch_and_a_tag_of_one_name_is_ambiguous_when_typed_unqualified(self) -> None:
        git, resolver = _world()
        git.refs["heads/both"] = ("commit", "b" * 40)
        git.refs["tags/both"] = ("commit", "a" * 40)
        with pytest.raises(PinError, match="both a branch and a tag"):
            await resolver._qualify("o", "r", "both", "main")
        assert await resolver._qualify("o", "r", "refs/heads/both", "main") == "refs/heads/both"


class TestAMissingCommitIsNeverAnsweredByATag:
    async def test_a_commit_pin_with_a_ref_is_refused_when_the_commit_is_missing_though_a_tag_has_its_name(self) -> None:
        git, resolver = _world()
        git.refs[f"tags/{'9' * 40}"] = ("commit", "a" * 40)  # no commit has this id; a tag of the same name does
        with pytest.raises(PinError, match="does not exist"):
            await _resolve(resolver, f"acme/widgets@{'9' * 40}~main")

    async def test_a_pin_with_no_ref_still_reads_a_tag_named_like_a_commit(self) -> None:
        git, resolver = _world()
        git.refs[f"tags/{'9' * 40}"] = ("commit", "a" * 40)
        target = await _resolve(resolver, f"acme/widgets@{'9' * 40}")
        assert target.sha == "a" * 40  # type: ignore[attr-defined]


class TestTags:
    @pytest.mark.parametrize(
        ("tag", "commit"),
        [("v1", "a" * 40), ("v2", "b" * 40), ("release/1.0", "a" * 40), ("20231101", "a" * 40), ("deadbeef", "b" * 40)],
    )
    async def test_lightweight_annotated_nested_and_hex_only_tags_resolve_to_their_commit(self, tag: str, commit: str) -> None:
        _, resolver = _world()
        target = await _resolve(resolver, f"acme/widgets@{tag}")
        assert (target.sha, target.pinned, target.label) == (commit, True, f"pin:{tag}")  # type: ignore[attr-defined]

    async def test_a_tag_of_a_tree_is_refused(self) -> None:
        _, resolver = _world()
        with pytest.raises(PinError, match="not a commit"):
            await _resolve(resolver, "acme/widgets@tree-tag")

    async def test_a_cyclic_annotated_tag_cannot_loop(self) -> None:
        git, resolver = _world()
        git.refs["tags/loop"] = ("tag", "L" * 40)
        git.tag_objects["L" * 40] = ("tag", "L" * 40)
        with pytest.raises(PinError):
            await _resolve(resolver, "acme/widgets@loop")

    async def test_a_missing_tag_says_so_and_an_abbreviated_sha_is_told_to_use_the_full_id(self) -> None:
        _, resolver = _world()
        with pytest.raises(PinError, match="no tag 'v9'"):
            await _resolve(resolver, "acme/widgets@v9")
        with pytest.raises(PinError, match="40-character"):
            await _resolve(resolver, "acme/widgets@abc1234")

    async def test_a_forty_hex_tag_name_is_found_when_no_commit_has_that_id(self) -> None:
        git, resolver = _world()
        name = "c0ffee" * 6 + "c0ff"
        git.refs[f"tags/{name}"] = ("commit", "a" * 40)
        target = await _resolve(resolver, f"acme/widgets@{name}")
        assert target.sha == "a" * 40  # type: ignore[attr-defined]


@pytest.mark.parametrize("status", [403, 429, 500])
async def test_an_unqualified_ref_whose_lookup_fails_is_an_error_not_an_absent_ref(status: int) -> None:
    from unittest.mock import MagicMock

    git, resolver = _world()
    git.refs["heads/both"] = ("commit", "a" * 40)
    real = git.get_git_ref

    async def flaky(owner: str, repo: str, ref: str) -> MagicMock:
        if ref == "heads/both":
            res = MagicMock()
            res.success, res.data, res.error, res.status_code = False, None, "boom", status
            return res
        return await real(owner, repo, ref)

    resolver.c.data_source.get_git_ref = flaky
    with pytest.raises(PinError, match="could not read heads/both"):
        await resolver._qualify("acme", "widgets", "both", "main")
