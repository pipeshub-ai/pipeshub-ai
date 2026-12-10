"""The exclude matcher equals real git over everything the admission accepts, byte semantics included (TC-1, TC-2).

Oracle: ``git ls-files -o --exclude-from``. Generators draw multi-byte names (2, 3 and 4 byte, NFC and NFD) against
``?`` and classes, star runs, ``**`` forms, dir-only patterns, dotfiles. Two seeds are fixed and one is fresh on every run (printed on failure; PATH_MATCH_SEED replays it).
"""

from __future__ import annotations

import os
import random
import secrets
from typing import TYPE_CHECKING

import pytest

from app.modules.parsers.code_parser import path_match
from app.modules.parsers.code_parser.path_match import PathMatcher, refusal
from tests.support.git_oracle import (
    NAMES,
    NFC,
    NFD,
    exclude_selection,
    init_repo,
    random_files,
    write_tree,
)

if TYPE_CHECKING:
    from pathlib import Path

ATOMS = [
    "?", "??", "caf?", "z?z", "[!a]", "[a-c]", "[ab]", "*", "**", "a*", "*b", "?b", "a?", NFC, NFD, "docs", "Docs", "x.py",
    ".*", "漢?", "?字", "é", "*.cc", "[0-9]*", "src", "chrome", "content", "a.b", "1", "[.-0]", "a[ -~]b",
]
# Atoms the admission must refuse; each is drawn with a neighbour so the pattern is otherwise plausible.
REFUSED_ATOMS = ["[é]", "[漢]", "***", "a**", "**b", "a**b", "[^x]", "[a/b]", "[:]", "[[:digit:]]", "[]a]", "[!]]", "[z-a]", "a\\*b", "[a"]


def _pattern(rng: random.Random, atoms: list[str]) -> str:
    p = "/".join(rng.choice(atoms) for _ in range(rng.randint(1, 3)))
    r = rng.random()
    if r < 0.2:
        p = "/" + p
    elif r < 0.3:
        p = "**/" + p
    elif r < 0.4:
        p = p + "/**"
    elif r < 0.45:
        p = "a/**/" + p
    return p + "/" if rng.random() < 0.3 else p


def _fresh_seed() -> int:
    """A new seed on every run, printed in the failure message (PATH_MATCH_SEED replays it). Drawn inside the test, not at
    collection, so every pytest-xdist worker collects the same test ids."""
    pinned = os.environ.get("PATH_MATCH_SEED")
    return int(pinned) if pinned else secrets.randbits(31)


@pytest.mark.parametrize("seed", [31337, 2718])
def test_admitted_patterns_select_exactly_what_git_excludes(seed: int, tmp_path: Path) -> None:
    _check_against_git(seed, tmp_path)


def test_admitted_patterns_select_exactly_what_git_excludes_at_a_fresh_seed(tmp_path: Path) -> None:
    _check_against_git(_fresh_seed(), tmp_path)


def _check_against_git(seed: int, tmp_path: Path) -> None:
    """One tree on disk per seed and one git call per pattern (the oracle is batched, not run per pair)."""
    rng = random.Random(seed)
    root = tmp_path / "w"
    init_repo(root)
    files = random_files(rng, 400)
    write_tree(root, files)
    checked = pairs = 0
    disagreements: list[tuple[str, str, bool, bool]] = []
    for _ in range(300):
        pattern = _pattern(rng, ATOMS)
        if refusal(pattern) is not None:
            continue
        truth = exclude_selection(root, pattern, files)
        matcher = PathMatcher([pattern])
        checked += 1
        for f in files:
            pairs += 1
            if matcher.matches(f) != (f in truth):
                disagreements.append((pattern, f, f in truth, matcher.matches(f)))
    assert checked >= 100 and pairs >= 20000, (seed, checked, pairs)
    assert not disagreements, f"seed {seed}: {len(disagreements)} of {pairs} pairs disagree with git, first: {disagreements[:5]}"


@pytest.mark.parametrize(
    ("pattern", "path", "git_says"),
    [
        ("caf?", "café", False),  # `?` is one byte in git; é is two
        ("?", "é", False),
        ("caf??", "café", True),
        ("src", "a/src/x.py", True),
        ("/content", "content/browser/x.cc", True),
        ("third_party/blink/web_tests", "third_party/blink/web_tests/a/b.html", True),
        ("docs/*/*", "docs/readme.md", False),
        ("renderer/", "a/renderer", False),
        ("content/", "components/autofill/content/browser/x.cc", True),
        ("**/**", "x/y", True),  # QA-GH2D0-1: a last `**` after a middle `**`
        ("a/**/**", "a/x/y", True),
        ("/**/**", "x/y", True),
        ("x/**/**/", "x/d/f", True),
        ("a[.-0]b", "a/b", False),  # QA-GH2D0-2: a range spanning `/` never matches it
        ("a[ -~]b", "x/a/b", False),
        ("a[*-0]b", "a/b/c", False),
        ("x/a[.-0]b", "x/a/b", False),  # anchored: the segments are joined, a class must still not cross `/`
        ("x/a[ -~]b", "x/a/b/c", False),
    ],
)
def test_named_cases_agree_with_git_and_with_the_matcher(pattern: str, path: str, git_says: bool, tmp_path: Path) -> None:
    root = tmp_path / "w"
    init_repo(root)
    write_tree(root, [path])
    assert (path in exclude_selection(root, pattern, [path])) is git_says
    assert PathMatcher([pattern]).matches(path) is git_says


@pytest.mark.parametrize("atom", REFUSED_ATOMS)
def test_constructs_git_and_the_matcher_read_differently_are_refused(atom: str) -> None:
    assert refusal(atom) is not None
    assert refusal(f"a/{atom}") is not None


@pytest.mark.parametrize(
    "pattern",
    ["", "   ", "/", "!x", "#x", "a//b", "//foo", "foo//", "/foo//", "///", "a/./b", "a/../b", "a\tb", "a\\b", "a\ud800b"],
)
def test_other_unsafe_patterns_are_refused(pattern: str) -> None:
    assert refusal(pattern) is not None


@pytest.mark.parametrize(
    "pattern",
    ["chrome", "/content/", "**/fixtures/**", "*.snap", "docs/", "a[bc]d", "x[!a]y", "[a-c]*", "café", "漢?", "**", "a/**/b"],
)
def test_ordinary_patterns_are_admitted(pattern: str) -> None:
    assert refusal(pattern) is None


def test_one_alternation_serves_any_number_of_patterns(tmp_path: Path) -> None:
    patterns = [f"dir{i}/sub{i}" for i in range(500)] + ["web_tests"]
    matcher = PathMatcher(patterns)
    assert matcher.matches("a/web_tests/x.html")
    assert matcher.matches("dir499/sub499/z")
    assert not matcher.matches("dir499/other/z")


def test_names_cover_every_byte_length() -> None:
    assert {len(n.encode()) - len(n) for n in NAMES} >= {0, 1, 2, 3}


def test_a_lone_surrogate_is_refused_by_name() -> None:
    assert "not valid text" in (refusal("a\ud800b") or "")


def _work(monkeypatch: pytest.MonkeyPatch, pattern: str, path: str) -> int:
    """The positions the matcher visits for one path: the unit of work, counted (no clock, so load cannot move it)."""
    visited = 0
    real = path_match._advance

    def counting(tokens: object, states: set[int], part: bytes) -> set[int]:
        nonlocal visited
        visited += len(states)
        return real(tokens, states, part)

    monkeypatch.setattr(path_match, "_advance", counting)
    PathMatcher([pattern]).matches(path)
    return visited


def test_matching_is_linear_in_the_path_whatever_the_number_of_double_stars(monkeypatch: pytest.MonkeyPatch) -> None:
    """QA-GH2D0-4: a repository chooses its paths, so no count of `**` may make a path cost exponential. The work is counted:
    at most (pattern segments + 1) positions per path segment, which a backtracking matcher exceeds by orders of magnitude."""
    for stars in (3, 4, 5, 7, 9):
        pattern = "**/" + "/".join(["a/**"] * (stars - 1)) + "/a/z"
        for depth in (160, 400, 801):
            path = "/".join(["a"] * depth + ["y"])
            assert refusal(pattern) is None
            segments = len(pattern.split("/"))
            assert _work(monkeypatch, pattern, path) <= (segments + 1) * (depth + 1), (stars, depth)


def test_work_grows_in_proportion_to_the_path_not_faster(monkeypatch: pytest.MonkeyPatch) -> None:
    pattern = "**/a/**/a/**/a/**/a/**/z"
    work = {depth: _work(monkeypatch, pattern, "/".join(["a"] * depth + ["y"])) for depth in (400, 800, 1600)}
    assert work[800] <= work[400] * 2.2 and work[1600] <= work[800] * 2.2, work  # linear doubles; exponential multiplies


def test_a_class_stays_inside_one_segment_in_every_form() -> None:
    for pattern, path in (("a[.-0]b", "a/b/f"), ("a[.-0]b", "a/b"), ("a[!x]b", "a/b"), ("a[ -~]b", "x/a/b")):
        assert PathMatcher([pattern]).matches(path) is False, (pattern, path)
    assert PathMatcher(["a[.-0]b"]).matches("a.b")
