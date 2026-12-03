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
