"""Pin and include entries: parsing, canonical form, matching by repository id, and tag-name syntax equal to git's ."""

from __future__ import annotations

import random
import subprocess

import pytest

from app.connectors.core.registry.code_indexing_flags import (
    include_paths_filter_field,
    pinned_revisions_filter_field,
)
from app.connectors.core.registry.code_repo_entries import (
    EntryError,
    canonical_include,
    canonical_pin,
    code_include_for,
    code_pin_for,
    entries_awaiting_lookup,
    entries_nested,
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


class TestOnlyTheInOperatorIsSupported:
    """The sync reads the entries' values and ignores the operator, so "not in" would act as the opposite of what it says."""

    @pytest.mark.parametrize("key", ["pinned_revisions", "include_paths"])
    def test_a_save_with_not_in_is_refused_for_either_field(self, key: str) -> None:
        text = f"o/r@{SHA}" if key == "pinned_revisions" else "o/r:src/"
        problems = entry_problems({key: {"operator": "not_in", "value": [text]}})
        assert problems and key in problems[0] and "not_in" in problems[0]

    @pytest.mark.parametrize("key", ["pinned_revisions", "include_paths"])
    def test_in_and_an_empty_value_are_accepted(self, key: str) -> None:
        text = f"o/r@{SHA}" if key == "pinned_revisions" else "o/r:src/"
        assert entry_problems({key: {"operator": "in", "value": [text]}}) == []
        assert entry_problems({key: {"operator": "not_in", "value": []}}) == []  # nothing is selected either way

    def test_the_fields_offer_only_in_to_the_ui(self) -> None:
        for field in (pinned_revisions_filter_field(), include_paths_filter_field()):
            assert field.operators == ["in"]
            assert field.to_schema_dict()["operators"] == ["in"]


class TestAdmissionOfMalformedRows:
    def test_an_oversized_repository_id_is_an_entry_error_not_a_crash(self) -> None:
        with pytest.raises(EntryError):
            parse_pin_entry(f"o/r#{'9' * 4301}@v1")
        assert parse_pin_entry("o/r#42@v1").repo_id == 42

    def test_an_option_object_without_an_id_is_refused_whatever_the_field(self) -> None:
        for key in ("pinned_revisions", "include_paths"):
            problems = entry_problems({key: {"operator": "in", "value": [{"label": "src/"}]}})
            assert problems and "no `id`" in problems[0]
        assert entry_problems({"include_paths": {"operator": "in", "value": []}}) == []
        assert entry_problems({"include_paths": {"operator": "in", "value": [{"id": "o/r:src/", "label": "x"}]}}) == []

    def test_an_identical_second_copy_of_a_pin_is_refused(self) -> None:
        text = "o/r#5@v1"
        assert entry_problems({"pinned_revisions": {"operator": "in", "value": [text, text]}}, {"pinned_revisions": {"value": [text]}})

    def test_a_populated_row_without_an_operator_is_refused(self) -> None:
        assert entry_problems({"include_paths": {"type": "list", "value": ["o/r:src/"]}})
        assert entry_problems({"include_paths": {"type": "list", "value": []}}) == []  # an unset row stays valid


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
    """skipped, such an entry would sync its repository unpinned or whole; the reason is named."""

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


def test_a_space_after_the_colon_is_not_part_of_the_include_spec() -> None:
    assert parse_include_entry("acme/app: chrome/").spec == "chrome/"
    assert canonical_include(parse_include_entry("acme/app:  chrome/ ")) == "acme/app:chrome/"


@pytest.mark.parametrize("owner", ["octo_corp", "a_b_c", "Org-1_x"])
def test_an_owner_with_an_underscore_is_admitted(owner: str) -> None:
    """Enterprise Managed User logins carry an underscore."""
    assert parse_include_entry(f"{owner}/app:src/").owner == owner
    assert parse_pin_entry(f"{owner}/app@v1").owner == owner


@pytest.mark.parametrize("owner", ["_octo", "octo_", "-octo"])
def test_an_owner_cannot_begin_or_end_with_a_separator(owner: str) -> None:
    with pytest.raises(EntryError):
        parse_include_entry(f"{owner}/app:src/")


def test_every_example_in_the_include_paths_description_selects_a_file_the_built_in_rules_keep() -> None:
    """An example that the built-in rules drop (``third_party/``) would be refused on every sync as selecting nothing."""
    import re

    from app.modules.parsers.code_parser.path_policy import PathPolicy

    examples = re.findall(r"`owner/repo:([^`]+)`", include_paths_filter_field().description)
    assert examples
    for spec in examples:
        concrete = spec.replace("*", "x").rstrip("/") + "/main.cc"
        assert PathPolicy(include_specs=(spec,)).keeps_file(concrete), spec


def test_a_lone_slash_is_refused_by_the_grammar() -> None:
    from app.connectors.core.registry.code_indexing_flags import exclude_path_problems

    assert exclude_path_problems({SyncFilterKey.EXCLUDE_PATHS.value: {"value": ["/"]}}, {})


@pytest.mark.parametrize("entry", ["*", "**", "/*", "/**", "**/*", "**/**", "/**/*", "?*", "*?", "**/?*"])
def test_an_exclude_that_matches_every_path_is_refused_on_save(entry: str) -> None:
    from app.connectors.core.registry.code_indexing_flags import exclude_path_problems

    sent = {SyncFilterKey.EXCLUDE_PATHS.value: {"value": [entry]}}
    assert "every file" in " ".join(exclude_path_problems(sent, {}))
    assert exclude_path_problems(sent, sent) == []  # an entry already saved keeps working as it did
    for fine in ("docs/", "*.md", "**/fixtures/**", "src/*.snap", "?x", "a*"):
        assert exclude_path_problems({SyncFilterKey.EXCLUDE_PATHS.value: {"value": [fine]}}, {}) == [], fine


def test_entries_that_each_keep_something_but_keep_nothing_together_are_refused() -> None:
    from app.connectors.core.registry.code_indexing_flags import exclude_path_problems

    key = SyncFilterKey.EXCLUDE_PATHS.value
    together = ["**/", "/*.*", "/[!.]*"]
    assert exclude_path_problems({key: {"value": together}}, {})
    # a new entry that completes a stored list which kept something
    assert exclude_path_problems({key: {"value": together}}, {key: {"value": together[:1]}})
    # a list that already left out everything before this save is not held against a save that adds nothing
    assert exclude_path_problems({key: {"value": together}}, {key: {"value": together}}) == []


@pytest.mark.parametrize("entry", ["**/", "*/", "*/*"])
def test_an_exclude_that_leaves_out_only_the_folders_or_only_the_nested_files_is_accepted(entry: str) -> None:
    from app.connectors.core.registry.code_indexing_flags import exclude_path_problems

    assert exclude_path_problems({SyncFilterKey.EXCLUDE_PATHS.value: {"value": [entry]}}, {}) == []


def test_the_catch_all_message_is_not_under_the_git_reads_it_differently_header() -> None:
    from app.connectors.core.registry.code_indexing_flags import exclude_path_problems

    msg = " ".join(exclude_path_problems({SyncFilterKey.EXCLUDE_PATHS.value: {"value": ["**/**"]}}, {}))
    assert "every file of every repository" in msg and "git reads these differently" not in msg


def _problems(new: list[str], stored: list[str]) -> list[str]:
    from app.connectors.core.registry.code_indexing_flags import exclude_path_problems

    key = SyncFilterKey.EXCLUDE_PATHS.value
    return exclude_path_problems({key: {"value": new}}, {key: {"value": stored}})


def test_a_stored_entry_the_grammar_now_refuses_still_counts_against_a_new_one() -> None:
    assert _problems(["**.*", "/[!.]*"], ["**.*"])  # `**.*` is applied by the sync with its older reading and keeps nothing with the addition
    # stored `["**/", "/*.*"]` keeps root files with no dot (Makefile, LICENSE): the addition empties the repository
    assert _problems(["**/", "/*.*", "/[!.]*"], ["**/", "/*.*"])
    assert _problems(["**/", "/*.*"], ["**/", "/*.*"]) == []  # no addition: saved as it was


def test_a_real_addition_to_a_list_that_kept_something_is_refused_and_one_that_changes_nothing_is_not() -> None:
    assert _problems(["**/", "/[!.]*", "/*.*"], ["**/"])  # the addition leaves nothing
    assert _problems(["**/", "docs/"], ["**/"]) == []  # the addition leaves something
    assert _problems(["**/", "/*.*"], ["**/", "/*.*"]) == []  # no addition at all


def test_a_nested_file_with_no_dot_is_among_the_probes() -> None:
    from app.connectors.core.registry.code_indexing_flags import excludes_every_probe

    assert not excludes_every_probe(["*.*"])  # lib/Makefile and the root's Makefile stay
    assert not excludes_every_probe(["**/", "/*.*"])  # the root's Makefile stays
    assert excludes_every_probe(["*.*", "**/*"])


CATCH_ALL_LISTS = [
    ["*"], ["**/**"], ["/**/*"], ["?*"], ["**/", "/*.*", "/[!.]*"], ["**/", "/*.*", "/?*"], ["*.*", "**/*", "/*"], ["/*", "*/"], ["**"],
]
LEGITIMATE_LISTS = [
    ["*.py", "*.md", "*.y*ml", "Makefile"],      # index a TypeScript codebase
    ["*.py", "docs/", ".github/", "Makefile"],
    ["**/*.py", "*.md", "*.yml", "Makefile"],
    ["/*.*", "src/", "docs/", "a/", "lib/", ".github/"],
]


@pytest.mark.parametrize("entries", CATCH_ALL_LISTS)
def test_every_catch_all_list_is_refused(entries: list[str]) -> None:
    assert _problems(entries, [])


@pytest.mark.parametrize("entries", LEGITIMATE_LISTS)
def test_a_list_that_names_real_extensions_is_accepted(entries: list[str]) -> None:
    assert _problems(entries, []) == []


def test_the_exemption_holds_a_save_only_to_what_it_adds() -> None:
    # stored `["**/", "/*.*", "/[!.]*"]` kept nothing before: adding `docs/` to it does not make the save the cause
    assert _problems(["**/", "/*.*", "/[!.]*", "docs/"], ["**/", "/*.*", "/[!.]*"]) == []


def test_a_stored_legacy_entry_counts_on_the_stored_side_as_well() -> None:
    # `**.*` (the grammar refuses it now, the sync applies it) keeps files with no dot: the stored list kept something, and the addition empties it
    assert _problems(["**.*", "/[!.]*"], ["**.*"])
    # and the stored list that already left everything out, legacy entry included, is not held against a save that adds `docs/`
    assert _problems(["**.*", "/[!.]*", "docs/"], ["**.*", "/[!.]*"]) == []


def test_the_nested_dot_less_file_is_a_probe_of_its_own() -> None:
    from app.connectors.core.registry.code_indexing_flags import excludes_every_probe

    assert not excludes_every_probe(["*.*", "/Makefile"])      # only lib/Makefile stays: the dotted files and the root's Makefile go


def test_a_list_that_leaves_only_a_root_file_with_an_unknown_extension_is_accepted() -> None:
    assert _problems(["*.py", "Makefile", "*/", "*.md"], []) == []      # only q.zz9 stays


def test_a_list_that_leaves_only_a_nested_file_with_an_unknown_extension_is_accepted() -> None:
    assert _problems(["*.py", "*.md", "*.y*ml", "Makefile", "/*.*"], []) == []      # only zz9/q.zz9 stays


class TestNestedProjectPaths:
    """A GitLab project lives in groups and subgroups: its entries name the whole path (``group/sub/project``)."""

    def test_a_subgroup_project_is_read_with_its_group_path_as_owner(self) -> None:
        pin = parse_pin_entry("grp/sub.team/proj#12@v1", nested=True)
        assert (pin.owner, pin.name, pin.repo_id, pin.full_name) == ("grp/sub.team", "proj", 12, "grp/sub.team/proj")
        include = parse_include_entry("grp/a/b/proj:src/", nested=True)
        assert (include.owner, include.name, include.spec) == ("grp/a/b", "proj", "src/")
        assert canonical_pin(pin) == "grp/sub.team/proj#12@v1"

    @pytest.mark.parametrize("text", ["grp/sub/proj@v1", "a/b/c:src/"])
    def test_github_stays_two_segments(self, text: str) -> None:
        parser = parse_pin_entry if "@" in text else parse_include_entry
        with pytest.raises(EntryError):
            parser(text)

    @pytest.mark.parametrize("text", ["grp//proj@v1", "grp/-sub/proj@v1", "/proj@v1", "proj@v1"])
    def test_malformed_nested_paths_are_refused(self, text: str) -> None:
        with pytest.raises(EntryError):
            parse_pin_entry(text, nested=True)

    def test_a_save_judges_nested_entries_only_for_a_connector_that_has_them(self) -> None:
        values = {"pinned_revisions": {"operator": "in", "value": ["grp/sub/proj@v1"]}}
        assert entry_problems(values, None, nested=True) == []
        assert "expected `owner/repo`" in entry_problems(values)[0]
        assert entries_nested("GitLab") and entries_nested("GitLab Personal")
        assert not entries_nested("GitHub Teams")

    def test_a_nested_entry_pins_its_project_by_id_and_by_name(self) -> None:
        filters = FilterCollection.model_validate({"filters": [{
            "key": SyncFilterKey.PINNED_REVISIONS.value, "type": "list", "operator": "in", "value": ["grp/sub/proj#12@v1"],
        }]})
        assert code_pin_for(filters, 12, "grp/renamed/proj", nested=True).revision == "v1"  # a rename keeps the pin
        assert code_pin_for(filters, 13, "grp/sub/proj", nested=True) is None  # a new project with the old name does not inherit it
        assert code_pin_for(filters, 12, "grp/sub/proj") is None  # not read by a connector without nested paths

    def test_the_gitlab_fields_name_projects_and_their_examples_hold_up(self) -> None:
        import re

        from app.modules.parsers.code_parser.path_policy import PathPolicy

        pin, include = pinned_revisions_filter_field(nested=True), include_paths_filter_field(nested=True)
        assert "group/project@v1.2.0" in pin.description and "repository" not in pin.description
        assert "Projects without an entry are synced in full" in include.description
        for spec in re.findall(r"`group/project:([^`]+)`", include.description):
            assert PathPolicy(include_specs=(spec,)).keeps_file(spec.replace("*", "x").rstrip("/") + "/main.cc"), spec
        assert pinned_revisions_filter_field().description == pinned_revisions_filter_field(nested=False).description
        assert "`owner/repo@v1.2.0`" in pinned_revisions_filter_field().description
