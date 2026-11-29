"""The include rule and the truncated-walk viability test equal git's pathspec selection (TC-4, TC-5, TC-19 rows).

Oracle: ``GIT_INDEX_FILE=<tmp> git read-tree <sha>`` then ``git ls-files -- ':(top,glob)<spec>' ':(top,glob)<spec>/**'``.
Generators draw wildcard specs, classes and ``?`` against multi-byte names (2, 3, 4 bytes, NFC and NFD).
"""

from __future__ import annotations

import os
import random
import secrets
import subprocess
from typing import TYPE_CHECKING

import pytest

from app.modules.parsers.code_parser.path_match import (
    spec_refusal,
    spec_selects,
    spec_viable,
)
from tests.support.git_oracle import (
    GIT_ENV,
    NFC,
    NFD,
    commit_all,
    include_selection,
    init_repo,
    random_files,
    write_tree,
)

if TYPE_CHECKING:
    from pathlib import Path

NAMES = ["chrome", "content", "components", "ab", "a", "b", ".hidden", NFC, NFD, "漢", "x.cc", "a.b", "c1", "renderer", "é", "\U0001f600x"]
SEGS = [
    "chrome", "c*", "*", "?", "??", "[ab]", "[!a]*", "[a-c]*", "caf?", "漢", "?漢", "**", ".*", "*.cc", "x.cc",
    "content", "[c]*", "?x", "[0-9]?", "é", "co*ts",
]


def _spec(rng: random.Random) -> str:
    segs = [rng.choice(SEGS) for _ in range(rng.randint(1, 3))]
    if segs == ["**"]:
        segs.append("content")
    spec = "/".join(segs)
    return spec + "/" if rng.random() < 0.3 else spec


def _fresh_seed() -> int:
    """A new seed on every run, printed in the failure message (PATH_MATCH_SEED replays it). Drawn inside the test, not at
    collection, so every pytest-xdist worker collects the same test ids."""
    pinned = os.environ.get("PATH_MATCH_SEED")
    return int(pinned) if pinned else secrets.randbits(31)


def test_the_oracle_command_runs(tmp_path: Path) -> None:
    """r2 named ``git ls-tree -- ':(top,glob)..'``, which git refuses; the oracle used here must exit 0."""
    root = tmp_path / "r"
    init_repo(root)
    write_tree(root, ["chrome/a.cc"])
    sha = commit_all(root)
    assert include_selection(root, sha, "chrome/", tmp_path / "idx") == {"chrome/a.cc"}
    refused = subprocess.run(["git", "ls-tree", "-r", sha, "--", ":(top,glob)chrome"], cwd=root, capture_output=True, env=GIT_ENV, check=False)
    assert refused.returncode != 0


@pytest.mark.parametrize("seed", [4242, 2718])
def test_selection_equals_git_and_no_folder_holding_a_selected_file_is_judged_not_viable(seed: int, tmp_path: Path) -> None:
    _check_against_git(seed, tmp_path)


def test_selection_equals_git_at_a_fresh_seed(tmp_path: Path) -> None:
    _check_against_git(_fresh_seed(), tmp_path)


def _check_against_git(seed: int, tmp_path: Path) -> None:
    rng = random.Random(seed)
    pairs = specs = 0
    bad_select: list[tuple[str, str, bool]] = []
    bad_viable: list[tuple[str, str]] = []
    for n in range(6):
        root = tmp_path / f"r{n}"
        init_repo(root)
        files = random_files(rng, 120, NAMES)
        write_tree(root, files)
        sha = commit_all(root)
        for k in range(90):
            spec = _spec(rng)
            if spec_refusal(spec) is not None:
                continue
            specs += 1
            truth = include_selection(root, sha, spec, tmp_path / f"idx{n}_{k}")
            for f in files:
                pairs += 1
                if spec_selects(spec, f) != (f in truth):
                    bad_select.append((spec, f, f in truth))
            folders = {"/".join(f.split("/")[:i]) for f in truth for i in range(1, len(f.split("/")))}
            bad_viable.extend((spec, folder) for folder in sorted(folders) if not spec_viable(spec, folder))
    assert specs >= 200 and pairs >= 15000, (seed, specs, pairs)
    assert not bad_select, f"seed {seed}: {len(bad_select)} of {pairs} disagree with git, first: {bad_select[:5]}"
    assert not bad_viable, f"folders holding a selected file judged not viable: {bad_viable[:5]}"


@pytest.mark.parametrize(
    ("spec", "path", "selected"),
    [
        ("chrome/", "chrome/a/x.cc", True),
        ("chrome", "ios/chrome/y.mm", False),  # root-anchored: not `ios/chrome`
        ("ch*", "chromium.txt", True),
        ("ch*", "chrome/a/x.cc", True),  # a directory that matches includes everything below it
        ("chrome/*", "chrome/a/x.cc", True),
        ("components/*/content", "components/x/content/z.cc", True),
        ("**/content/", "components/x/content/z.cc", True),
        ("[a-c]*", "a/x.cc", True),
        ("caf?", "café", False),  # `?` is one byte
    ],
)
def test_named_selection_cases(spec: str, path: str, selected: bool) -> None:
    assert spec_selects(spec, path) is selected


@pytest.mark.parametrize("spec", ["a:b", "[^x]", "[a/b]", "[:]", "[é]", "a\\*", "***", "x**y", "[[:digit:]]", "[z-a]", "!a"])
def test_specs_outside_the_admitted_grammar_are_refused(spec: str) -> None:
    assert spec_refusal(spec) is not None


def test_a_class_spec_is_viable_where_a_name_regex_without_classes_would_say_no() -> None:
    """r2 built viability from ``name_regex`` (no classes): spec `[a-c]*/` then judged folder `a` not viable."""
    assert spec_viable("[a-c]*/", "a")
    assert spec_viable("[a-c]*/deep", "abc")
    assert not spec_viable("[a-c]*/deep", "z")
