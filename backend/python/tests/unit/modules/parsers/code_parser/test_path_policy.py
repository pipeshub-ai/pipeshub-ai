"""Which paths get records: built-in rules, .gitattributes and admin excludes (P-1, P-6, P-7)."""
import pytest

from app.connectors.core.registry.code_indexing_flags import (
    code_exclude_globs,
    code_indexing_filters_changed,
    sync_filters_changed_beyond_branch,
)
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.gitlab.repos import _should_skip_dotfile_repo_path
from app.modules.parsers.code_parser.file_role import (
    FileRole,
    classify_file_role,
    should_index_code_file,
    should_index_code_folder,
)
from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
from app.modules.parsers.code_parser.path_policy import PathPolicy


@pytest.mark.parametrize("path", [
    "Tests/CartTests.swift", "src/UnitTests/Parser.cs", "pkg/testdata/sample.go",
    "app/tests.py", "lib/cart_test.dart", "src/ParserSpec.scala", "src/CartIT.java",
    "e2e/login.e2e-spec.ts", "tests/stub.pyi",
])
def test_more_test_layouts_are_tests(path: str) -> None:
    assert classify_file_role(path) is FileRole.TEST


@pytest.mark.parametrize(("path", "indexed"), [
    ("dist/app.js", False),
    ("bin/run.sh", False),
    ("packages/web/dist/bundle.js", False),
    ("packages/web/build/main.css", False),
    # A package named like an output dir, holding source, is source.
    ("com/acme/build/Builder.java", True),
    ("tools/build/make_release.py", True),
    ("src/main/java/com/acme/build/Step.java", True),
    # bin/ and env/ are output only at the top.
    ("scripts/bin/deploy.sh", True),
    ("config/env/settings.py", True),
])
def test_output_dirs_are_judged_by_depth_and_content(path: str, indexed: bool) -> None:
    assert should_index_code_file(path)[0] is indexed


def test_a_deeper_build_folder_is_walked_not_pruned() -> None:
    assert not should_index_code_folder("dist")
    assert should_index_code_folder("packages/web/build")
    assert not should_index_code_folder("packages/web/dist")
    assert not should_index_code_folder("node_modules/x")


def test_admin_globs_exclude_files_and_prune_folders() -> None:
    policy = PathPolicy(exclude_globs=("docs/", "**/fixtures/**", "*.snap", " "))
    assert not policy.keeps_file("docs/conf.py")
    assert not policy.keeps_file("src/a/fixtures/data.py")
    assert not policy.keeps_file("ui/__snapshots__/a.snap")
    assert policy.keeps_file("src/app.py")
    assert not policy.keeps_folder("docs")
    assert policy.keeps_folder("src")


def test_a_credential_file_stays_out_whatever_the_repo_says() -> None:
    policy = PathPolicy(linguist=parse_linguist_exclusions(".env -linguist-generated\n"))
    assert not policy.keeps_file(".env")


@pytest.mark.parametrize("path", [".kube/config", "deploy/.docker/config.json"])
def test_a_tool_folder_credential_is_judged_by_its_path(path: str) -> None:
    """GitLab passes (path, name): the name alone (`config`) would not say it is a credential."""
    name = path.rsplit("/", 1)[-1]
    assert not PathPolicy().keeps_file(path)
    assert not PathPolicy().keeps_file(path, name)
    assert should_index_code_file(path, name)[0] is False
    forced_in = PathPolicy(linguist=parse_linguist_exclusions(f"{path} -linguist-generated\n"))
    assert forced_in.linguist.forces_in(path)
    assert not forced_in.keeps_file(path, name)
    assert _should_skip_dotfile_repo_path(path)


def test_a_credential_name_is_judged_when_the_path_is_empty() -> None:
    assert should_index_code_file("", "client_secret.json")[0] is False


def test_gitattributes_can_force_a_path_back_in() -> None:
    rules = parse_linguist_exclusions(
        "dist/** linguist-generated\n"
        "dist/sdk.js -linguist-generated\n"
        "vendor/patched/** -linguist-vendored\n"
    )
    assert rules.forces_in("dist/sdk.js") and not rules.forces_in("dist/other.js")
    assert not rules.forces_in("src/app.py"), "no matching rule is not a force"
    policy = PathPolicy(linguist=rules)
    assert policy.keeps_file("dist/sdk.js")
    assert not policy.keeps_file("dist/other.js")
    assert policy.keeps_folder("dist"), "walked to reach the forced file"
    assert policy.keeps_folder("vendor/patched")
    assert not PathPolicy().keeps_folder("dist")


def test_exclude_globs_come_from_the_sync_filter() -> None:
    filters = FilterCollection.model_validate({"filters": [{
        "key": SyncFilterKey.EXCLUDE_PATHS.value, "type": "list", "operator": "in",
        "value": ["docs/", "  ", "*.snap"],
    }]})
    assert code_exclude_globs(filters) == ("docs/", "*.snap")
    assert code_exclude_globs(None) == ()


def _flag(value: bool) -> dict:
    return {"operator": "is", "type": "boolean", "value": value}


def test_a_test_files_toggle_is_a_code_filter_change() -> None:
    def section(**switches: bool) -> dict:  # the stored ``filters.indexing`` section
        return {"values": {k: _flag(v) for k, v in switches.items()}}

    old = section(test_files=False)
    assert code_indexing_filters_changed(old, section(test_files=True))
    assert not code_indexing_filters_changed(old, section(test_files=False))
    assert not code_indexing_filters_changed({}, section(documents=True))


def test_code_filters_changed_reads_the_values_wrapper() -> None:
    """The stored shape is ``{"values": {...}}``: reading the top level saw no change ever."""
    old = {"values": {"code_files": _flag(True), "test_files": _flag(False)}}
    new = {"values": {"code_files": _flag(True), "test_files": _flag(True)}}
    assert code_indexing_filters_changed(old, new)
    assert code_indexing_filters_changed({"values": {"code_files": _flag(True)}}, {"values": {"code_files": _flag(False)}})
    assert not code_indexing_filters_changed(old, {"values": dict(old["values"])})


def test_code_filters_flat_shape_still_works() -> None:
    assert code_indexing_filters_changed({"code_files": _flag(True)}, {"code_files": _flag(False)})
    assert not code_indexing_filters_changed({"code_files": _flag(True)}, {"values": {"code_files": _flag(True)}})


def test_a_test_files_row_removed_while_off_is_no_change() -> None:
    old = {"values": {"code_files": _flag(True), "test_files": _flag(False)}}
    assert not code_indexing_filters_changed(old, {"values": {"code_files": _flag(True)}})


def test_a_manual_mode_switch_counts_as_change_for_a_code_connector() -> None:
    old = {"values": {"code_files": _flag(True)}}
    new = {"values": {"code_files": _flag(True), "enable_manual_sync": _flag(True)}}
    assert code_indexing_filters_changed(old, new)


def test_a_manual_mode_switch_without_code_rows_is_no_code_change() -> None:
    old = {"values": {"pages": _flag(True)}}
    new = {"values": {"pages": _flag(True), "enable_manual_sync": _flag(True)}}
    assert not code_indexing_filters_changed(old, new)


def test_a_branch_change_alone_is_no_full_resync() -> None:
    """The connector sees its checkpoint's branch differ and syncs the difference."""
    repos = {"repo_ids": {"operator": "in", "value": ["acme/widgets"]}}

    def branch(name: str) -> dict:
        return {"branch": {"operator": "in", "type": "select", "value": [name]}}

    old = {"values": {**repos, **branch("main")}}
    assert not sync_filters_changed_beyond_branch(old, {"values": {**repos, **branch("release")}})
    assert not sync_filters_changed_beyond_branch(old, {"values": dict(repos)})
    assert not sync_filters_changed_beyond_branch({"values": dict(repos)}, old)
    # A repository swap is each repository's own: the added one syncs in full, the scope reconcilers remove the other.
    other = {"values": {"repo_ids": {"operator": "in", "value": ["acme/gadgets"]}, **branch("release")}}
    assert not sync_filters_changed_beyond_branch(old, other)
    excluded = {"values": {**old["values"], "exclude_paths": {"operator": "in", "type": "list", "value": ["docs/"]}}}
    assert sync_filters_changed_beyond_branch(old, excluded)


def test_an_include_entry_change_alone_is_no_scope_change() -> None:
    repos = {"repo_ids": {"operator": "in", "value": ["acme/widgets"]}}
    inc = lambda *e: {"values": {**repos, "include_paths": {"operator": "in", "type": "list", "value": list(e)}}}  # noqa: E731
    assert not sync_filters_changed_beyond_branch(inc("acme/widgets#1:src/"), inc("acme/widgets#1:src/", "acme/widgets#1:docs/"))
    assert not sync_filters_changed_beyond_branch(inc("acme/widgets#1:src/"), {"values": dict(repos)})
