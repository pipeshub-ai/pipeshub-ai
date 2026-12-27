"""The GitLab pin resolver: a tag, or a commit proven to be on a branch or tag of THIS project, and the lookup that saves entries."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.registry.code_repo_canonical import (
    CanonicalisationError,
    canonicalise_entries,
)
from app.connectors.core.registry.code_repo_entries import parse_pin_entry
from app.connectors.sources.gitlab.pins import EntryLookup, PinError, PinResolver

pytestmark = pytest.mark.anyio

_PATH = "grp/sub/proj"
_ID = 7
A, B, C = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _ok(data: object) -> SimpleNamespace:
    return SimpleNamespace(success=True, data=data, error=None, status_code=200)


def _fail(status: int, error: str = "boom") -> SimpleNamespace:
    return SimpleNamespace(success=False, data=None, error=error, status_code=status)


class Source:
    """A data source whose answers a test sets: tags, branches, commits and merge bases (ancestry pairs)."""

    def __init__(self) -> None:
        self.tags: dict[str, str] = {}
        self.branches: dict[str, str] = {}
        self.commits: set[str] = set()
        self.ancestors: set[tuple[str, str]] = set()  # (ancestor, descendant)
        self.merge_base_failure: SimpleNamespace | None = None
        self.calls: list[str] = []

    def get_tag(self, project_id: object = None, tag: str = "") -> SimpleNamespace:
        self.calls.append(f"tag:{tag}")
        return _ok(SimpleNamespace(name=tag, commit={"id": self.tags[tag]})) if tag in self.tags else _fail(404)

    def get_branch(self, project_id: object = None, branch: str = "") -> SimpleNamespace:
        self.calls.append(f"branch:{branch}")
        return _ok(SimpleNamespace(name=branch, commit={"id": self.branches[branch]})) if branch in self.branches else _fail(404)

    def get_commit(self, project_id: object = None, sha: str = "") -> SimpleNamespace:
        self.calls.append(f"commit:{sha[:1]}")
        return _ok(SimpleNamespace(id=sha)) if sha in self.commits else _fail(404)

    def get_merge_base(self, project_id: object = None, ref_a: str = "", ref_b: str = "") -> SimpleNamespace:
        self.calls.append("merge_base")
        if self.merge_base_failure is not None:
            return self.merge_base_failure
        if (ref_a, ref_b) in self.ancestors:
            return _ok({"id": ref_a})
        if (ref_b, ref_a) in self.ancestors:
            return _ok({"id": ref_b})
        return _fail(404)


def _resolver(src: Source) -> PinResolver:
    c = MagicMock()
    c.data_source = src

    async def ds_call(method: object, **kwargs: object) -> object:
        return method(**kwargs)  # type: ignore[operator]

    c.runtime.ds_call = AsyncMock(side_effect=ds_call)
    return PinResolver(c)


def _pin(text: str) -> object:
    return parse_pin_entry(text, nested=True)


class TestTag:
    async def test_a_tag_resolves_to_the_commit_it_names(self) -> None:
        src = Source()
        src.tags["v1"] = A
        target = await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}#{_ID}@v1"))
        assert (target.label, target.sha, target.pinned) == ("pin:v1", A, True)

    async def test_a_missing_tag_is_a_pin_error_naming_it_and_never_falls_back(self) -> None:
        with pytest.raises(PinError, match="has no tag 'v9'"):
            await _resolver(Source()).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@v9"))

    async def test_a_rate_limit_is_not_read_as_a_missing_tag(self) -> None:
        src = Source()
        src.get_tag = lambda project_id=None, tag="": _fail(429, "slow down")  # type: ignore[method-assign]
        with pytest.raises(PinError, match="could not read tag 'v1'"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@v1"))


    async def test_an_annotated_tag_resolves_to_the_commit_it_peels_to_not_the_tag_object(self) -> None:
        """GitLab answers an annotated tag with ``target`` = the tag object and ``commit`` = the peeled commit."""
        src = Source()
        src.tags["v1"] = A
        plain = src.get_tag

        def annotated(project_id: object = None, tag: str = "") -> SimpleNamespace:
            res = plain(project_id, tag)
            res.data = {"name": tag, "target": "f" * 40, "message": "release", "commit": {"id": A}}  # a dict, as the REST answer
            return res

        src.get_tag = annotated  # type: ignore[method-assign]
        target = await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}#{_ID}@v1"))
        assert target.sha == A and target.label == "pin:v1"

    async def test_a_tag_read_as_a_python_gitlab_object_is_read_through_attributes(self) -> None:
        src = Source()
        src.tags["v1"] = B  # the fake answers an object whose ``commit`` is a dict
        target = await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}#{_ID}@v1"))
        assert target.sha == B

    async def test_a_deleted_tag_costs_one_call(self) -> None:
        src = Source()
        with pytest.raises(PinError, match="has no tag 'v1'"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}#{_ID}@v1"))
        assert src.calls == ["tag:v1"]


class TestCommit:
    async def test_a_commit_on_the_default_branch_is_accepted_and_the_proof_is_the_tip(self) -> None:
        src = Source()
        src.commits.add(A)
        src.branches["main"] = B
        src.ancestors.add((A, B))
        target = await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"))
        assert (target.sha, target.ref, target.ref_tip) == (A, "refs/heads/main", B)

    async def test_a_commit_that_is_not_an_ancestor_is_refused(self) -> None:
        """A commit of a fork, or one force-pushed away, is not on the branch: the merge base is not the commit itself."""
        src = Source()
        src.commits.add(A)
        src.branches["main"] = B  # no ancestry pair: merge base answers 404
        with pytest.raises(PinError, match="not an ancestor of refs/heads/main"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"))

    async def test_a_commit_below_the_tip_that_descends_from_it_is_refused(self) -> None:
        src = Source()
        src.commits.add(A)
        src.branches["main"] = B
        src.ancestors.add((B, A))  # the tip is A's ancestor: A is ahead of the branch
        with pytest.raises(PinError, match="not an ancestor"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"))

    async def test_a_failed_ancestry_check_is_not_worded_as_an_answer(self) -> None:
        src = Source()
        src.commits.add(A)
        src.branches["main"] = B
        src.merge_base_failure = _fail(500, "gitaly down")
        with pytest.raises(PinError, match="could not check whether commit .* try again"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"))

    async def test_the_named_ref_may_be_a_tag_and_a_commit_that_is_the_tip_needs_no_merge_base(self) -> None:
        src = Source()
        src.commits.add(A)
        src.tags["release"] = A
        src.calls.clear()
        target = await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}~refs/tags/release"))
        assert target.ref == "refs/tags/release" and "merge_base" not in src.calls

    async def test_an_unchanged_tip_is_not_proven_twice(self) -> None:
        src = Source()
        src.commits.add(A)
        src.branches["main"] = B
        src.ancestors.add((A, B))
        verified = {"sha": A, "ref": "refs/heads/main", "tip": B}
        await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"), verified=verified)
        assert "merge_base" not in src.calls

    async def test_a_moved_tip_is_proven_again(self) -> None:
        src = Source()
        src.commits.add(A)
        src.branches["main"] = C
        src.ancestors.add((A, C))
        verified = {"sha": A, "ref": "refs/heads/main", "tip": B}
        await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"), verified=verified)
        assert "merge_base" in src.calls

    async def test_a_commit_with_a_ref_is_never_stood_in_for_by_a_tag_named_like_it(self) -> None:
        src = Source()
        src.tags[A] = B
        src.branches["main"] = B
        with pytest.raises(PinError, match="does not exist"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}~refs/heads/main"))

    async def test_an_unknown_commit_and_an_abbreviation_are_told_apart(self) -> None:
        with pytest.raises(PinError, match="does not exist"):
            await _resolver(Source()).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"))
        with pytest.raises(PinError, match="40-character"):
            await _resolver(Source()).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@abcdef1"))


    async def test_the_peeled_commit_of_an_annotated_tag_proves_a_pin_given_as_the_tag_object_id(self) -> None:
        """``git rev-parse v1`` of an annotated tag prints the tag object; GitLab's commit API answers it with the commit it names."""
        src = Source()
        tag_object = "f" * 40
        src.branches["main"] = B
        src.commits.add(tag_object)  # the commit API resolves the object id
        src.get_commit = lambda project_id=None, sha="": _ok(SimpleNamespace(id=A))  # type: ignore[method-assign]
        src.ancestors.add((A, B))
        target = await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}#{_ID}@{tag_object}"))
        assert target.sha == A

    async def test_a_commit_of_unrelated_history_is_refused_as_not_an_ancestor_not_as_a_failure(self) -> None:
        src = Source()
        src.branches["main"] = B
        src.commits.add(A)  # no merge base with the tip: a 404 from GitLab
        with pytest.raises(PinError, match="not an ancestor"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}@{A}"))

    async def test_a_ref_that_is_both_a_branch_and_a_tag_is_refused_when_the_run_resolves_it(self) -> None:
        """An entry saved before a tag of the same name was pushed: the run refuses it rather than choose one."""
        src = Source()
        src.commits.add(A)
        src.branches["release"] = A
        src.tags["release"] = A
        with pytest.raises(PinError, match="both a branch and a tag"):
            await _resolver(src).resolve(_ID, _PATH, "main", _pin(f"{_PATH}#{_ID}@{A}~release"))


class TestSaveLookup:
    """What saving a pin does against the real shape of GitLab's answers: the id is the project's, the typed id is never trusted."""

    def _connector(self, src: Source, project: object) -> MagicMock:
        c = MagicMock()
        c.data_source = SimpleNamespace(get_project=lambda pid: _ok(project) if pid == _PATH else _fail(404),
                                        get_tag=src.get_tag, get_branch=src.get_branch)

        async def ds_call(method: object, *args: object, **kwargs: object) -> object:
            return method(*args, **kwargs)  # type: ignore[operator]

        c.runtime.ds_call = AsyncMock(side_effect=ds_call)
        c.entry_lookup = EntryLookup(c)
        return c

    def _project(self) -> SimpleNamespace:
        return SimpleNamespace(id=_ID, path_with_namespace=_PATH, default_branch="main")

    async def test_entries_of_a_subgroup_project_are_stored_with_its_id_and_a_qualified_ref(self) -> None:
        src = Source()
        src.branches["release/1.2"] = A
        values = {
            "pinned_revisions": {"operator": "in", "value": [f"{_PATH}@{A}~release/1.2"]},
            "include_paths": {"operator": "in", "value": [f"{_PATH}:src/"]},
        }
        await canonicalise_entries(values, self._connector(src, self._project()))
        assert values["pinned_revisions"]["value"] == [f"{_PATH}#{_ID}@{A}~refs/heads/release/1.2"]
        assert values["include_paths"]["value"] == [f"{_PATH}#{_ID}:src/"]

    async def test_an_id_that_is_not_the_projects_is_refused(self) -> None:
        with pytest.raises(CanonicalisationError, match="is not the id"):
            await canonicalise_entries({"include_paths": {"operator": "in", "value": [f"{_PATH}#99:src/"]}},
                                       self._connector(Source(), self._project()))

    async def test_a_project_that_is_not_there_is_named(self) -> None:
        with pytest.raises(CanonicalisationError, match="not found"):
            await canonicalise_entries({"include_paths": {"operator": "in", "value": ["grp/missing:src/"]}},
                                       self._connector(Source(), self._project()))

    async def test_a_name_that_is_both_a_branch_and_a_tag_is_refused(self) -> None:
        src = Source()
        src.branches["x"] = A
        src.tags["x"] = A
        with pytest.raises(CanonicalisationError, match="both a branch and a tag"):
            await canonicalise_entries({"pinned_revisions": {"operator": "in", "value": [f"{_PATH}@{A}~x"]}},
                                       self._connector(src, self._project()))
