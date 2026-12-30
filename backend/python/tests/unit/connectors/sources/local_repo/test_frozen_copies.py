"""The frozen copies of earlier releases are those releases: pinned by the digest of the syntax tree of the release's own source, and, where git has
the release, rebuilt from it and compared. A copy that was edited (or reformatted into something else) fails."""

# ruff: noqa: ANN201
from __future__ import annotations

import pytest

from tests.support import frozen_copies as fc
from tests.support.ast_pin import ast_digest

CASES = [(copy, name) for copy, files in fc.RELEASES.items() for name in files]


@pytest.mark.parametrize(("copy", "name"), CASES)
def test_a_frozen_copy_is_the_syntax_tree_of_its_release(copy, name):
    assert ast_digest(fc.SUPPORT / copy / name) == fc.PINS[copy][name], f"{copy}/{name} is not the release it names: it must not be edited"


@pytest.mark.parametrize(("copy", "name"), CASES)
def test_the_pin_of_a_frozen_copy_is_the_digest_of_the_release_source_in_git(copy, name):
    commit, path = fc.RELEASES[copy][name]
    source = fc.release_source(commit, path, f"tests.support.{copy}")
    if source is None:
        pytest.skip(f"{commit} is not in this checkout's history")  # a shallow clone; the pin above still holds the copy to the digest
    import ast
    import hashlib

    assert hashlib.sha256(ast.dump(ast.parse(source), include_attributes=False).encode()).hexdigest() == fc.PINS[copy][name]


def test_every_frozen_copy_directory_is_listed_and_excluded_from_ruff():
    import tomllib

    listed = set(fc.RELEASES)
    on_disk = {p.name for p in fc.SUPPORT.iterdir() if p.is_dir() and (p.name.startswith("release_before_") or p.name == "old_release")}
    assert on_disk == listed
    exclude = tomllib.loads((fc.SUPPORT.parents[1] / "pyproject.toml").read_text("utf-8"))["tool"]["ruff"]["extend-exclude"]
    assert {f"tests/support/{c}" for c in listed} <= set(exclude)
