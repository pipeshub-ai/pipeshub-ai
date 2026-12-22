"""The set-based path check (`IgnoreStack.path_ignored`) must give the matcher's answer for every path, and the matcher must give git's answer for a newline in a name.

The reference is the definition the push used before the index existed: ``ignored`` asked for every folder prefix and for the file. The worlds
put rule-like names at every depth, as folders and as files, because a rule that is not dir-only also applies to folders.
"""

# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import os
import random

import pytest

from app.connectors.sources.local_folder import scan
from app.connectors.sources.local_repo import store
from tests.support.cpu_budget import thread_cpu

POOL = [
    "src", "lib", "a", "dist", "build", "node_modules", "x.egg-info", "pkg.png", "assets.zip", "foo.min.js", "data.db", ".DS_Store",
    "package-lock.json", "yarn.lock", "out", "vendor", "coverage", "café", "naïve.py", ".hidden", "a.so", "Build", "dist2", "b.map",
    "c.class", "README.md", "main.cc", "x.lock.d", "venv", "z.pyc", ".venv", ".git", "a\nb", "t.min.js", "keep.lock", "docs",
]
RULE_LINES = [
    "node_modules/", "*.lock", "*.png", ".DS_Store", "build/", "/vendor/", "/coverage/", "*.min.js", "package-lock.json", "docs/", "*.so/", "tmp",
    "/top.log", "a/b", "*.egg-info/", ".git/", "*/x", "*/x/", "*.d/y",
]
SEEDS = [0, 11, 5, "fresh"]  # "fresh" is a new seed on every run (printed), or IGNORE_FRESH_SEED; a literal id keeps pytest-xdist workers in agreement


def seed_of(seed) -> int:
    return int(os.environ.get("IGNORE_FRESH_SEED") or random.SystemRandom().randrange(2**31)) if seed == "fresh" else seed


def reference(stack: scan.IgnoreStack, path: str) -> bool:
    parts = path.split("/")
    return any(stack.ignored("/".join(parts[:i]), True) for i in range(1, len(parts))) or stack.ignored(path, False)


def worlds(seed: int, n: int):
    rng = random.Random(seed)
    for _ in range(n):
        yield "/".join(rng.choice(POOL) for _ in range(rng.randint(1, 12)))


def plain_stack(lines: list[str]) -> scan.IgnoreStack:
    return scan.IgnoreStack().extended("", scan.parse_ignore(lines))


def _shipped_rules_agree(seed, worlds_count: int) -> None:
    seed = seed_of(seed)
    print("seed", seed)
    stack = store._DEFAULT_IGNORE
    assert stack._index() is not None  # the shipped list is plain, so the sets are really in use
    for path in worlds(seed, worlds_count):
        assert stack.path_ignored(path) == reference(stack, path), path


@pytest.mark.parametrize("seed", SEEDS)
def test_the_fast_path_equals_the_matcher_for_the_shipped_rules(seed):
    _shipped_rules_agree(seed, 300)  # the per-PR depth: a few seconds, also under coverage


@pytest.mark.stress  # the deep sweep: nightly (stress-nightly.yml), skipped in the per-PR job
@pytest.mark.parametrize("seed", SEEDS)
def test_the_fast_path_equals_the_matcher_for_the_shipped_rules_deep(seed):
    _shipped_rules_agree(seed, 2500)


@pytest.mark.parametrize("seed", SEEDS)
def test_the_fast_path_equals_the_matcher_for_random_plain_stacks(seed):
    seed = seed_of(seed)
    print("seed", seed)
    rng = random.Random(seed)
    for _ in range(10):
        stack, used = scan.IgnoreStack(), []
        for _layer in range(rng.randint(1, 3)):
            lines = rng.sample(RULE_LINES, rng.randint(1, 8))
            used += lines
            stack = stack.extended("", scan.parse_ignore(lines))
        # a star-slash pattern ("*/x") is not a plain rule: only the matcher decides it
        assert (stack._index() is None) == any(line.startswith(("*/", "*.d/")) for line in used)
        for path in worlds(rng.randrange(2**31), 150):
            assert stack.path_ignored(path) == reference(stack, path), (path, [[r.regex.tokens for r in rs] for _, rs in stack.layers][:1])


def test_a_star_slash_pattern_is_not_a_plain_rule_and_the_matcher_decides_it():
    stack = plain_stack(["*/x", "*/x/", "*.d/y"])
    assert stack._index() is None
    for path in ("p q/x", "a/x/b", "a.d/y", "z/a.d/y", "x"):
        assert stack.path_ignored(path) == reference(stack, path), path
    assert stack.path_ignored("p q/x") and stack.path_ignored("a.d/y")


def test_a_negation_alone_keeps_a_stack_off_the_sets():
    stack = scan.IgnoreStack().extended("", scan.parse_ignore(["*.lock"])).extended("", scan.parse_ignore(["!keep.lock"]))
    assert stack._index() is None  # without this the sets would say "ignored" for keep.lock
    assert not stack.path_ignored("keep.lock") and stack.path_ignored("yarn.lock")


def test_a_layer_with_a_negation_or_a_general_glob_or_a_folder_scope_stays_on_the_matcher():
    base = scan.parse_ignore(["*.lock", "*.png"])
    for later_base, later in (("", ["!keep.lock", "!docs/*.png"]), ("", ["*.[ch]"]), ("", ["a/**/b"]), ("docs", ["*.tmp"])):
        stack = scan.IgnoreStack().extended("", base).extended(later_base, scan.parse_ignore(later))
        assert stack._index() is None
        for path in ("keep.lock", "yarn.lock", "docs/a.png", "img/a.png", "docs/x.tmp", "x/y.c", "a/q/b"):
            assert stack.path_ignored(path) == reference(stack, path), path
    stack = scan.IgnoreStack().extended("", base).extended("", scan.parse_ignore(["!keep.lock", "!docs/*.png"]))
    assert not stack.path_ignored("keep.lock") and not stack.path_ignored("docs/a.png") and stack.path_ignored("yarn.lock")


# ---- negative controls: the shapes the review found, which the generators above must be able to tell from the matcher -------------------

def _rules(lines):
    out = []
    for raw in lines:
        d = raw.endswith("/")
        s = raw.rstrip("/")
        anchored = "/" in s
        out.append((s.lstrip("/"), d, anchored))
    return out


def _wrong_file_name_only(path: str, lines) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(name.endswith(t[1:]) if t.startswith("*") else name == t for t, d, a in _rules(lines) if not d and not a)


def test_the_generator_tells_a_suffix_check_on_the_file_name_only_from_the_matcher():
    lines = scan.PUSHED_REPO_IGNORES
    stack = plain_stack(lines)
    assert any(_wrong_file_name_only(p, lines) != reference(stack, p) for p in worlds(0, 4000))


def test_the_generator_tells_first_hit_from_last_match_with_a_negation():
    stack = scan.IgnoreStack().extended("", scan.parse_ignore(["*.lock"])).extended("", scan.parse_ignore(["!keep.lock"]))
    assert reference(stack, "keep.lock") is False and "keep.lock".endswith(".lock")  # a first-hit check says ignored


# ---- newline in a name: git ignores below such a directory, and so does the matcher now ------------------------------------------------

def test_a_newline_in_a_directory_name_does_not_hide_a_rule():
    stack = plain_stack(scan.DEFAULT_IGNORES)
    assert stack.ignored("x.png", False) and stack.ignored("a\nb/x.png", False)
    assert reference(stack, "a\nb/x.png") and store.is_ignored("a\nb/x.png")
    assert not stack.ignored("a\nb/x.py", False)
    assert plain_stack(["**/x"]).ignored("a\nb/x", False) and plain_stack(["a/**"]).ignored("a/b\nc", False)


def test_hostile_patterns_stay_linear_on_a_name_full_of_newlines():
    stack = plain_stack(["*" * 100 + ".x", "a/" + "**/" * 30 + "z"])
    name = ("ab\n" * 1400) + "q"
    with thread_cpu() as cpu:
        assert not stack.ignored(name, False)
    assert cpu.seconds < 5
