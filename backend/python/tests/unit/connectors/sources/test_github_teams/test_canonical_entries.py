"""Saving pin and include entries: each repository is looked up, its id is written, a typed id is never trusted, and a pin's
containing ref is resolved under heads/ and tags/ of that repository and stored qualified."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.connectors.core.registry.filters import SyncFilterKey
from app.connectors.core.registry.code_repo_canonical import (
    CanonicalisationError,
    canonicalise_entries,
    needs_canonicalisation,
)
from tests.support.fake_github_git import FakeGitRepo
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
    ok_response,
)

pytestmark = pytest.mark.anyio
SHA = "a" * 40


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _values(pins: list[str] | None = None, includes: list[str] | None = None) -> dict:
    out: dict = {}
    if pins is not None:
        out[SyncFilterKey.PINNED_REVISIONS.value] = {"operator": "in", "value": pins}
    if includes is not None:
        out[SyncFilterKey.INCLUDE_PATHS.value] = {"operator": "in", "value": includes}
    return out


def _connector() -> tuple[MagicMock, FakeGitRepo]:
    git = FakeGitRepo()
    git.commit(SHA)
    git.refs["heads/main"] = ("commit", SHA)
    git.refs["heads/release/1"] = ("commit", SHA)
    git.refs["heads/both"] = ("commit", SHA)
    git.refs["tags/both"] = ("commit", SHA)
    c = make_mock_connector()
    git.wire(c)
    repos = {
        "acme/widgets": make_repo(repo_id=42, owner_login="Acme", name="widgets"),
        "acme/gadgets": make_repo(repo_id=43, owner_login="Acme", name="gadgets"),
    }

    async def get_repo(owner: str, name: str) -> MagicMock:
        found = repos.get(f"{owner}/{name}".lower().replace("acme/", "acme/"))
        if found is None:
            res = MagicMock()
            res.success, res.data, res.error, res.status_code = False, None, "Not Found", 404
            return res
        return ok_response(found)

    c.data_source.get_repo = get_repo
    return c, git


class TestCanonicalisation:
    async def test_the_id_and_the_canonical_names_are_written(self) -> None:
        c, _ = _connector()
        values = _values(pins=["acme/widgets@v1"], includes=["acme/widgets:chrome/", "acme/widgets:content/"])
        assert needs_canonicalisation(values)
        await canonicalise_entries(values, c)
        assert values[SyncFilterKey.PINNED_REVISIONS.value]["value"] == ["Acme/widgets#42@v1"]
        assert values[SyncFilterKey.INCLUDE_PATHS.value]["value"] == ["Acme/widgets#42:chrome/", "Acme/widgets#42:content/"]
        assert not needs_canonicalisation(values, values)

    async def test_a_commit_pin_without_a_branch_stores_none_so_a_renamed_default_branch_still_works(self) -> None:
        c, _ = _connector()
        values = _values(pins=[f"acme/widgets@{SHA}"])
        await canonicalise_entries(values, c)
        assert values[SyncFilterKey.PINNED_REVISIONS.value]["value"] == [f"Acme/widgets#42@{SHA}"]  # the default branch is read at run time

    async def test_a_typed_ref_is_qualified_by_looking_under_heads_then_tags(self) -> None:
        c, _ = _connector()
        values = _values(pins=[f"acme/widgets@{SHA}~release/1"])
        await canonicalise_entries(values, c)
        assert values[SyncFilterKey.PINNED_REVISIONS.value]["value"] == [f"Acme/widgets#42@{SHA}~refs/heads/release/1"]

    @pytest.mark.parametrize(
        ("entry", "message"),
        [
            (f"acme/widgets@{SHA}~both", "both a branch and a tag"),
            (f"acme/widgets@{SHA}~nope", "not a branch or tag"),
            (f"acme/widgets@{SHA}~refs/heads/nope", "does not exist"),
            ("acme/missing@v1", "was not found"),
            ("acme/widgets#7@v1", "not the id of"),  # a typed id is never trusted
        ],
    )
    async def test_entries_that_name_nothing_real_are_refused_by_name(self, entry: str, message: str) -> None:
        c, _ = _connector()
        with pytest.raises(CanonicalisationError, match=message):
            await canonicalise_entries(_values(pins=[entry]), c)

    @pytest.mark.parametrize("failing", ["heads/both", "tags/both", "heads/main"])
    @pytest.mark.parametrize("status", [403, 429, 500, 502])
    async def test_a_failed_ref_lookup_is_never_read_as_the_ref_being_absent(self, failing: str, status: int) -> None:
        """A rate limit on ``heads/<name>`` made a branch look absent, so a same-named tag was stored with no ambiguity check."""
        c, git = _connector()
        real = git.get_git_ref

        async def flaky(owner: str, repo: str, ref: str) -> MagicMock:
            if ref == failing:
                res = MagicMock()
                res.success, res.data, res.error, res.status_code = False, None, "boom", status
                return res
            return await real(owner, repo, ref)

        c.data_source.get_git_ref = flaky
        name = failing.split("/", 1)[1]
        with pytest.raises(CanonicalisationError, match=rf"could not look up refs/{failing}.*status {status}"):
            await canonicalise_entries(_values(pins=[f"acme/widgets@{SHA}~{name}"]), c)

    async def test_a_failed_lookup_of_a_qualified_ref_is_not_reported_as_missing(self) -> None:
        c, git = _connector()

        async def flaky(owner: str, repo: str, ref: str) -> MagicMock:
            res = MagicMock()
            res.success, res.data, res.error, res.status_code = False, None, "boom", 500
            return res

        c.data_source.get_git_ref = flaky
        with pytest.raises(CanonicalisationError, match="could not look up"):
            await canonicalise_entries(_values(pins=[f"acme/widgets@{SHA}~refs/heads/main"]), c)

    @pytest.mark.parametrize("status", [429, 500, 502])
    async def test_a_failed_repository_lookup_is_not_reported_as_a_missing_repository(self, status: int) -> None:
        c, _ = _connector()

        async def flaky(owner: str, name: str) -> MagicMock:
            res = MagicMock()
            res.success, res.data, res.error, res.status_code = False, None, "boom", status
            return res

        c.data_source.get_repo = flaky
        with pytest.raises(CanonicalisationError, match=rf"could not look up repository.*status {status}.*try again"):
            await canonicalise_entries(_values(pins=["acme/widgets@v1"]), c)

    async def test_a_typed_id_that_matches_is_kept(self) -> None:
        c, _ = _connector()
        values = _values(includes=["acme/widgets#42:src/"])
        await canonicalise_entries(values, c)
        assert values[SyncFilterKey.INCLUDE_PATHS.value]["value"] == ["Acme/widgets#42:src/"]

    async def test_stored_entries_need_no_call_but_a_new_one_with_a_typed_id_is_still_checked(self) -> None:
        stored = _values(pins=[f"o/r#1@{SHA}~refs/heads/main"], includes=["o/r#1:src/"])
        assert not needs_canonicalisation(stored, stored)
        assert not needs_canonicalisation({})
        assert needs_canonicalisation(stored)  # nothing stored: nothing is vouched for
        assert needs_canonicalisation(_values(pins=["o/r#1@v1"]), stored)  # a typed `#1` on a new entry is checked


class TestOnePinPerRepositoryOnTheCanonicalList:
    """QA-GH2-1: two typed names can be one repository; the duplicate check runs after the ids are written."""

    async def test_two_names_of_one_repository_are_refused(self) -> None:
        c, _ = _connector()
        values = _values(pins=["acme/widgets@v1", "ACME/Widgets@v2"])
        with pytest.raises(CanonicalisationError, match="one pin per repository"):
            await canonicalise_entries(values, c)

    async def test_a_new_name_beside_a_stored_pin_of_the_same_repository_is_refused(self) -> None:
        c, _ = _connector()
        stored = _values(pins=["Acme/widgets#42@v1"])
        values = _values(pins=["Acme/widgets#42@v1", "acme/widgets@v2"])
        with pytest.raises(CanonicalisationError, match="already has the pin"):
            await canonicalise_entries(values, c, stored)

    async def test_pins_of_two_repositories_are_fine(self) -> None:
        c, _ = _connector()
        values = _values(pins=["acme/widgets@v1", "acme/gadgets@v2"])  # two distinct repositories, two ids
        await canonicalise_entries(values, c)
        assert values[SyncFilterKey.PINNED_REVISIONS.value]["value"] == ["Acme/widgets#42@v1", "Acme/gadgets#43@v2"]
