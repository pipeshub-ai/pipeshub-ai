"""A file the path policy keeps never sits under a folder it refuses: the folder holding a kept file keeps its record.

Folder records are decided by ``PathPolicy.keeps_folder`` while files are decided by ``keeps_file``; a force-in rule
(`-linguist-vendored`) with a wildcard below a skipped folder (`vendor/*/src/**`, `third_party/**/keep.py`) must keep every
folder above the files it forces in."""
from __future__ import annotations

import random

import pytest

from app.modules.parsers.code_parser.gitattributes import parse_linguist_exclusions
from app.modules.parsers.code_parser.path_policy import PathPolicy

_SEGMENTS = [
    "src", "lib", "vendor", "node_modules", "build", "dist", "bin", "out", "target", "gen", "generated", "third_party",
    "a", "b", "pkg", "docs", "obj", "env", "tests", "__pycache__", "ours", "keep", ".venv", "coverage", "internal",
    "a-b.c", "x+y", "v1.2", "lib-x", "c++",
]
_NAMES = ["x.py", "keep.py", "a.go", "i.js", "app.min.js", "m.pb.go", "README.md", "x_pb2.py", "go.sum", "Makefile"]
_ATTRS = [
    "-linguist-vendored", "-linguist-generated", "linguist-vendored=false", "linguist-vendored",
    "-linguist-vendored -linguist-generated",
]


def _violations(seed: int, trials: int) -> dict[str, tuple[str, str]]:
    rng = random.Random(seed)
    bad: dict[str, tuple[str, str]] = {}
    for _ in range(trials):
        rules = "\n".join(
            "{}{}/{} {}".format(
                rng.choice(["", "/", "**/"]),
                "/".join(rng.choice([*_SEGMENTS, "*", "**"]) for _ in range(rng.randint(1, 4))),
                rng.choice(["**", "*.py", "keep.py", "*", "**/keep.py"]),
                rng.choice(_ATTRS),
            )
            for _ in range(rng.randint(0, 3))
        )
        policy = PathPolicy(linguist=parse_linguist_exclusions(rules))
        path = "/".join([*(rng.choice(_SEGMENTS) for _ in range(rng.randint(0, 4))), rng.choice(_NAMES)])
        if not policy.keeps_file(path, path.rsplit("/", 1)[-1]):
            continue
        folders = path.split("/")[:-1]
        for depth in range(1, len(folders) + 1):
            folder = "/".join(folders[:depth])
            if not policy.keeps_folder(folder):
                bad.setdefault(rules.replace("\n", " ; ") or "<no rules>", (path, folder))
                break
    return bad


@pytest.mark.parametrize("seed", [403017, 9921, 1797457506])
def test_a_kept_file_never_sits_under_a_refused_folder(seed: int) -> None:
    bad = _violations(seed, 6000)
    assert not bad, list(bad.items())[:5]


@pytest.mark.parametrize(("rules", "file_path"), [
    ("vendor/*/src/** -linguist-vendored", "vendor/lib/src/x.go"),
    ("third_party/**/keep.py -linguist-vendored", "third_party/a/b/keep.py"),
    ("obj/**/keep.py -linguist-vendored", "obj/x/y/keep.py"),
    ("/*/tests/**/keep.py -linguist-vendored", "build/tests/a/keep.py"),
    ("generated/**/keep.py linguist-vendored=false", "generated/a/keep.py"),
    ("vendor/l?b/src/** -linguist-vendored", "vendor/lib/src/x.go"),
    ("vendor/[lm]*/src/** -linguist-vendored", "vendor/lib/src/x.go"),
    ("vendor/a-b.c/*/keep.py -linguist-vendored", "vendor/a-b.c/q/keep.py"),
    ("third_party/x+y/**/k.py -linguist-vendored", "third_party/x+y/a/b/k.py"),
    ("vendor/c++/*/src/** -linguist-vendored", "vendor/c++/lib/src/x.go"),
    ("vendor/v1.2/**/k.py -linguist-vendored", "vendor/v1.2/a/k.py"),
    # a folder name holding a literal backslash: glob_regex escapes it, so the regex carries a double backslash
    (r"vendor/a\b/*/keep.py -linguist-vendored", r"vendor/a\b/q/keep.py"),
    (r"third_party/x\y/**/k.py -linguist-vendored", r"third_party/x\y/a/b/k.py"),
])
def test_the_live_shapes_keep_every_folder_above_the_forced_in_file(rules: str, file_path: str) -> None:
    policy = PathPolicy(linguist=parse_linguist_exclusions(rules + "\n"))
    assert policy.keeps_file(file_path, file_path.rsplit("/", 1)[-1])
    parts = file_path.split("/")[:-1]
    assert all(policy.keeps_folder("/".join(parts[:i])) for i in range(1, len(parts) + 1))


def test_a_folder_no_force_in_rule_can_reach_is_still_refused() -> None:
    policy = PathPolicy(linguist=parse_linguist_exclusions("vendor/*/src/** -linguist-vendored\n"))
    assert not policy.keeps_folder("node_modules")
    assert not policy.keeps_folder("build/lib")
