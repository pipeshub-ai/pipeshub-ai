"""PathPolicy applies Exclude Paths the way git does, for files and folders; stored patterns it cannot read fail closed."""

from __future__ import annotations

import pytest

from app.modules.parsers.code_parser.path_policy import PathPolicy


def _policy(*globs: str) -> PathPolicy:
    return PathPolicy(exclude_globs=globs)


@pytest.mark.parametrize(
    ("glob", "file", "excluded"),
    [
        ("app/blink/legacy_pages", "app/blink/legacy_pages/a/b.py", True),  # no trailing slash: the files go too
        ("src", "a/src/x.py", True),
        ("/content", "content/browser/x.cc", True),
        ("chrome", "chrome/browser/x.cc", True),
        ("renderer/", "a/renderer", False),  # a file named like the directory  # a directory-only pattern never matches a file
        ("docs/*/*", "docs/readme.md", False),
        ("caf?", "café/x.py", False),  # `?` is one byte in git
        ("content/", "components/autofill/content/browser/x.cc", True),
    ],
)
def test_files_follow_git(glob: str, file: str, excluded: bool) -> None:
    assert (not _policy(glob).keeps_file(file)) is excluded


def test_a_directory_only_pattern_excludes_the_folder_and_what_is_below() -> None:
    policy = _policy("fixtures/")
    assert not policy.keeps_folder("a/fixtures")
    assert not policy.keeps_file("a/fixtures/x.py")
    assert policy.keeps_file("a/fixtures.py")


def test_a_stored_pattern_the_matcher_does_not_admit_keeps_its_old_meaning_and_is_listed() -> None:
    policy = _policy("a[[:digit:]]b", "web_tests")
    assert policy.legacy_patterns and policy.legacy_patterns[0][0] == "a[[:digit:]]b"
    assert not policy.invalid_patterns
    assert not policy.keeps_file("x/web_tests/a.html")  # the other pattern still applies


def test_a_legacy_pattern_is_applied_with_its_old_meaning_not_only_listed() -> None:
    """QA-GH2D0-6 (M16): `!keep.txt` was a literal name under the old reader; it still excludes that file, and only it."""
    policy = _policy("!keep.txt")
    assert policy.legacy_patterns
    assert not policy.keeps_file("src/!keep.txt")
    assert policy.keeps_file("src/keep.txt")


def test_an_uncompilable_stored_pattern_is_reported_not_raised() -> None:
    policy = _policy("[z-a]/x", "web_tests")
    assert policy.invalid_patterns and policy.invalid_patterns[0][0] == "[z-a]/x"
    assert not policy.keeps_file("x/web_tests/a.html")  # one bad pattern does not break the others


class TestIncludeSpecs:
    """Include entries narrow what a repository keeps; exclude and the built-in rules still win."""

    def test_only_selected_paths_are_kept(self) -> None:
        policy = PathPolicy(include_specs=("src/",))
        assert policy.keeps_file("src/a/x.py")
        assert not policy.keeps_file("lib/x.py")
        assert not policy.keeps_file("ios/src/x.py")  # root-anchored

    def test_exclude_wins_over_include(self) -> None:
        policy = PathPolicy(include_specs=("src/",), exclude_globs=("src/generated",))
        assert policy.keeps_file("src/a.py")
        assert not policy.keeps_file("src/generated/b.py")

    def test_credentials_win_over_include(self) -> None:
        assert not PathPolicy(include_specs=("src/",)).keeps_file("src/.env")

    def test_folders_on_the_way_are_kept_and_siblings_are_not(self) -> None:
        policy = PathPolicy(include_specs=("src/a/**/*.py",))
        assert policy.keeps_folder("src")
        assert policy.keeps_folder("src/a/deep")
        assert not policy.keeps_folder("lib")

    def test_no_include_changes_nothing(self) -> None:
        assert PathPolicy().keeps_file("lib/x.py")


def test_a_repositorys_specs_are_compiled_once_whatever_their_number(monkeypatch) -> None:
    """QA-GH2-3: a fixed-size cache fell off a cliff above 256 specs (10 ms per path); the policy holds its own compiled specs."""
    from app.modules.parsers.code_parser import path_match

    compiled = 0
    real = path_match._Tokens.of.__func__

    def counting(cls: type, segments: list[str]) -> object:
        nonlocal compiled
        compiled += 1
        return real(cls, segments)

    monkeypatch.setattr(path_match._Tokens, "of", classmethod(counting))
    policy = PathPolicy(include_specs=tuple(f"dir{i}/sub{i}" for i in range(400)))
    for n in range(20):
        policy.keeps_file(f"dir{n}/sub{n}/file.py")
        policy.keeps_folder(f"dir{n}")
    assert compiled == 400, compiled
