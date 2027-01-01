"""A file parses to the same facts and blocks under any hash seed (CG58).

Each parse worker is its own process with its own PYTHONHASHSEED, so a pick that follows a set's order changes a
file's blocks between syncs. Rust's type table picked among `a::T` / `b::T` that way (ripgrep's `ignore/src/dir.rs`).
"""
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from app.modules.parsers.code_parser.code_file_parser import parse_code_to_blocks
from app.modules.parsers.code_parser.engine import parse_code
from tests.unit.modules.parsers.code_parser import test_rust_handlers

PYTHON_ROOT = Path(__file__).resolve().parents[5]
# 0 and 1 put one path first, 3 and 5 the other on the old rule (checked on CPython 3.12).
SEEDS = ("0", "1", "3", "5", "7")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

GLOBS = b"""fn from_overrides(x: overrides::Glob) { x.is_whitelist(); }
fn from_gitignore(x: &gitignore::Glob) { x.is_whitelist(); }
fn from_types(x: types::Glob) { x.is_whitelist(); }
fn placed(y: Glob) { y.from(); }
fn also_placed(y: gitignore::Glob) { y.from(); }
fn deeper(z: a::Glob) {}
fn deepest(z: b::a::Glob) {}
fn plain(w: Glob) {}
fn other(w: MyGlob) {}
"""
CORPUS = {"globs.rs": GLOBS, "handlers.rs": test_rust_handlers.SRC}


def digest(name: str, src: bytes) -> str:
    blocks = parse_code_to_blocks(src, name, name, "rust")
    dumped = UUID.sub("U", blocks.model_dump_json()) if blocks is not None else ""   # block ids are random by design
    return hashlib.sha256((repr(parse_code(src, "rust")) + dumped).encode()).hexdigest()


_CHILD = """
import sys
from tests.unit.modules.parsers.code_parser import test_parse_determinism as t
for name, src in sorted(t.CORPUS.items()):
    print(name, t.digest(name, src))
"""


def test_the_type_table_keeps_a_placed_path_and_drops_two_different_ones() -> None:
    table = parse_code(GLOBS, "rust").type_table
    assert "x" not in table   # three different Glob types: none of them
    assert table["y"] == "gitignore::Glob"   # `Glob` and `gitignore::Glob` are one type, the path placed
    assert table["z"] == "b::a::Glob"
    assert "w" not in table   # `MyGlob` is not `Glob` placed in a module


@pytest.mark.timeout(180)
def test_rust_parses_byte_identically_under_every_hash_seed() -> None:
    here = {name: digest(name, src) for name, src in CORPUS.items()}
    for seed in SEEDS:
        out = subprocess.run(
            [sys.executable, "-c", _CHILD], cwd=PYTHON_ROOT, capture_output=True, text=True, check=True, timeout=120,
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(PYTHON_ROOT)},
        ).stdout
        assert dict(line.split(" ", 1) for line in out.splitlines()) == here, f"PYTHONHASHSEED={seed}"
