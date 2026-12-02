"""Pin and include entries: parsing, canonical form, matching by repository id, and tag-name syntax equal to git's (TC-6, TC-19)."""

from __future__ import annotations

import random
import subprocess

import pytest

from app.connectors.core.registry.code_repo_entries import (
    EntryError,
    canonical_include,
    canonical_pin,
    code_include_for,
    code_pin_for,
    entries_awaiting_lookup,
    entry_problems,
    parse_include_entry,
    parse_pin_entry,
    qualified_ref_refusal,
    stored_entry_problem,
    tag_name_refusal,
)
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey

SHA = "a" * 40


def _filters(pins: list[str] | None = None, includes: list[str] | None = None) -> FilterCollection:
    rows = []
    if pins is not None:
        rows.append({"key": SyncFilterKey.PINNED_REVISIONS.value, "type": "list", "operator": "in", "value": pins})
    if includes is not None:
        rows.append({"key": SyncFilterKey.INCLUDE_PATHS.value, "type": "list", "operator": "in", "value": includes})
    return FilterCollection.model_validate({"filters": rows})


def _git_accepts_tag(name: str) -> bool:
    return subprocess.run(["git", "check-ref-format", f"refs/tags/{name}"], capture_output=True, check=False).returncode == 0


def test_tag_names_are_accepted_exactly_as_git_accepts_them() -> None:
    rng = random.Random(7)
    alphabet = [*"abcAB19._-/@{}~^:?*[\\ #%", "..", ".lock", "//", "@{", "é"]
    names = ["v1", "release/1.0", "20231101", "deadbeef", "cafe", "-x", "a.lock", "x/.y", "a..b", "a/", "/a", "a.", "@", "x@{y", "a b", "a~b", ""]
    names += ["".join(rng.choice(alphabet) for _ in range(rng.randint(1, 8))) for _ in range(1500)]
    # A leading `-` is the one deliberate deviation (git accepts it; it must never reach a command line as an option).
    wrong = [n for n in names if n and not n.startswith("-") and ((tag_name_refusal(n) is None) != _git_accepts_tag(n))]
    assert not wrong, wrong[:10]
    assert tag_name_refusal("-x") is not None


@pytest.mark.parametrize("typed", ["refs/pull/7/head", "refs/remotes/origin/x", "refs/notes/commits", "refs/changes/1/2", "refs/foo/x", "", " main"])
def test_refs_outside_this_repositorys_branches_and_tags_are_refused(typed: str) -> None:
    assert qualified_ref_refusal(typed) is not None


@pytest.mark.parametrize("typed", ["main", "release/2.x", "refs/heads/main", "refs/tags/v1", "pull/7/head"])
def test_branches_tags_and_unqualified_names_are_admitted(typed: str) -> None:
    # An unqualified `pull/7/head` is looked up under heads/ and tags/ only: if it exists there it is a real branch or tag.
    assert qualified_ref_refusal(typed) is None


class TestPinEntries:
    def test_tag_pin_round_trips_with_the_repository_id(self) -> None:
        entry = parse_pin_entry("Chromium/chromium#42@124.0.6367.60")
        assert (entry.owner, entry.name, entry.repo_id, entry.revision, entry.ref) == ("Chromium", "chromium", 42, "124.0.6367.60", None)
        assert canonical_pin(entry) == "Chromium/chromium#42@124.0.6367.60"

    def test_commit_pin_keeps_its_qualified_ref_and_lowercases_the_sha(self) -> None:
        entry = parse_pin_entry(f"o/r@{SHA.upper()}~refs/heads/branch-heads/1")
        assert entry.revision == SHA and entry.ref == "refs/heads/branch-heads/1"

    @pytest.mark.parametrize(
        "text",
        ["o/r", "o/r@", "@v1", "o/r@v1~main", f"o/r@{SHA}~refs/pull/7/head", f"o/r@{SHA}~", "o/r@a b", "o/r@-x", "just-a-name@v1", "o/r/x@v1"],
    )
    def test_malformed_entries_are_refused_with_the_entry_named(self, text: str) -> None:
        with pytest.raises(EntryError) as raised:
            parse_pin_entry(text)
        named = text.split("@")[0] or text  # `@v1` names no repository: the whole entry must be in the message
        assert named in str(raised.value) or text in str(raised.value)

    def test_a_commit_id_followed_by_a_newline_is_not_a_commit_id(self) -> None:
        """``$`` accepts a final newline: ``<sha>\n~main`` parsed as a commit pin whose revision held the newline."""
        for text in (f"o/r@{SHA}\n~main", f"o/r@{SHA}\n~refs/heads/main"):
            with pytest.raises(EntryError):
                parse_pin_entry(text)

    def test_hex_only_tag_names_are_tags(self) -> None:
        assert parse_pin_entry("o/r@20231101").revision == "20231101"
        assert parse_pin_entry("o/r@deadbeef").revision == "deadbeef"


class TestOptionObjectsAreReadByTheirId:
    """A LIST filter item may arrive as ``{"id": ..., "label": ...}``; its Python text used to be parsed, so a valid save was refused."""

    def test_an_option_object_pin_and_include_are_accepted_and_read(self) -> None:
        values = {
            "pinned_revisions": {"operator": "in", "value": [{"id": f"o/r@{SHA}", "label": "pin"}]},
            "include_paths": {"operator": "in", "value": [{"id": "o/r:src/", "label": "src/"}]},
        }
        assert entry_problems(values) == []
        assert entries_awaiting_lookup(values) == [f"o/r@{SHA}", "o/r:src/"]

    def test_an_option_object_is_read_from_the_filters_a_sync_holds(self) -> None:
        sync = _filters(pins=[{"id": f"o/r@{SHA}", "label": "x"}], includes=[{"id": "o/r:src/", "label": "x"}])  # type: ignore[list-item]
        assert code_pin_for(sync, 1, "o/r") is not None
        assert code_include_for(sync, 1, "o/r") == ("src/",)


class TestIncludeEntries:
    def test_round_trip_and_union_per_repository(self) -> None:
        assert canonical_include(parse_include_entry("o/r#7:chrome/")) == "o/r#7:chrome/"
        filters = _filters(includes=["o/r#7:chrome/", "o/r#7:content/", "o/other#8:docs/"])
        assert code_include_for(filters, 7, "o/r") == ("chrome/", "content/")
        assert code_include_for(filters, 9, "o/none") == ()

    @pytest.mark.parametrize("text", ["o/r:", "o/r", "o/r:a:b", "o/r:[^x]", "o/r:***", "o/r:[é]", "o/r:a\\b"])
    def test_specs_outside_the_grammar_are_refused(self, text: str) -> None:
        with pytest.raises(EntryError):
            parse_include_entry(text)


class TestMatchingByRepositoryId:
    def test_a_rename_keeps_the_pin_and_a_reused_name_does_not_inherit_it(self) -> None:
        filters = _filters(pins=["old/name#42@v1"])
        assert code_pin_for(filters, 42, "new/name") is not None  # renamed: same id
        assert code_pin_for(filters, 99, "old/name") is None  # a new repository with the old name

    def test_a_typed_entry_without_an_id_matches_by_name_case_insensitively(self) -> None:
        assert code_pin_for(_filters(pins=["Chromium/Chromium@v1"]), 5, "chromium/chromium") is not None

    def test_an_unlisted_repository_has_no_pin_and_no_include(self) -> None:
        filters = _filters(pins=["a/b#1@v1"], includes=["a/b#1:src/"])
        assert code_pin_for(filters, 2, "a/c") is None and code_include_for(filters, 2, "a/c") == ()
        assert code_pin_for(None, 1, "a/b") is None

    def test_a_malformed_stored_entry_never_applies_to_another_repository(self) -> None:
        assert code_pin_for(_filters(pins=["garbage"]), 1, "a/b") is None


class TestSaveProblems:
    @staticmethod
    def _values(pins: list[str] | None = None, includes: list[str] | None = None) -> dict:
        out: dict = {}
        if pins is not None:
            out[SyncFilterKey.PINNED_REVISIONS.value] = {"operator": "in", "value": pins}
        if includes is not None:
            out[SyncFilterKey.INCLUDE_PATHS.value] = {"operator": "in", "value": includes}
        return out

    def test_every_bad_entry_is_listed_in_one_message(self) -> None:
        problems = entry_problems(self._values(pins=["o/r@v1", "bad", f"o/r2@{SHA}~refs/pull/7/head"], includes=["o/r:[^x]", "o/r:src/"]))
        assert len(problems) == 1
        assert "'bad'" in problems[0] and "refs/pull/7/head" in problems[0] and "[^x]" in problems[0]
        assert "o/r@v1" not in problems[0] and "src/" not in problems[0]

    def test_two_pins_for_one_repository_are_refused_by_id_and_by_name(self) -> None:
        assert entry_problems(self._values(pins=["o/r#5@v1", "o/r2#5@v2"]))
        assert entry_problems(self._values(pins=["O/R@v1", "o/r@v2"]))

    def test_an_entry_already_stored_is_not_rejudged(self) -> None:
        stored = self._values(pins=["legacy-bad"])
        assert entry_problems(stored, stored) == []


class TestAStoredEntryThatDoesNotParseFailsItsOwnRepository:
    """QA-GH2-2: skipped, such an entry would sync its repository unpinned or whole; the reason is named."""

    def test_a_malformed_include_names_its_reason_for_its_repository_only(self) -> None:
        filters = _filters(includes=["o/new#7:a:b"])
        assert "`:`" in (stored_entry_problem(filters, 7, "o/new") or "")
        assert stored_entry_problem(filters, 8, "o/other") is None

    def test_a_malformed_pin_with_a_fork_pull_ref_is_named(self) -> None:
        filters = _filters(pins=[f"o/new#7@{SHA}~refs/pull/1/head"])
        assert "refs/pull" in (stored_entry_problem(filters, 7, "o/new") or "")

    def test_a_well_formed_entry_is_not_a_problem_and_an_unattributable_one_is_nobodys(self) -> None:
        assert stored_entry_problem(_filters(pins=["o/new#7@v1"], includes=["o/new#7:src/"]), 7, "o/new") is None
        assert stored_entry_problem(_filters(pins=["???@v1"]), 7, "o/new") is None
