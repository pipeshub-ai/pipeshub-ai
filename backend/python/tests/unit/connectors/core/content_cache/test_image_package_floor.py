"""The image's package floors for git mode (S8a TG-35, image CI half): ``scripts/check_image_git_floor.py``.

The logic runs here on recorded ``dpkg-query`` answers; the real packages are checked in the image itself by the arm64-smoke
workflow (it builds the app image and runs the script in it), and this module checks that the workflow does.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[7]
SCRIPT = ROOT / "scripts" / "check_image_git_floor.py"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_image_git_floor", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


floor = load()

TRIXIE = {
    ("-W", "-f=${Version}", "git"): "1:2.47.3-0+deb13u1",
    ("-W", "-f=${Depends}", "git"): "libc6 (>= 2.38), libcurl3t64-gnutls (>= 7.56.1), libexpat1 (>= 2.0.1), libpcre2-8-0 (>= 10.34), zlib1g (>= 1:1.2.0), git-man (>> 1:2.47.3), perl",
    ("-W", "-f=${Version}", "libcurl3t64-gnutls"): "8.14.1-2+deb13u2",
}


def fake(table: dict[tuple[str, ...], str]) -> Callable[[list[str]], str]:
    def run(args: list[str]) -> str:
        try:
            return table[tuple(args)]
        except KeyError:
            raise subprocess.CalledProcessError(1, args) from None

    return run


def test_the_recorded_trixie_answers_meet_the_floors() -> None:
    assert floor.check(fake(TRIXIE)) == []


def test_the_floors_are_the_measured_ones() -> None:
    assert (floor.GIT_FLOOR, floor.LIBCURL_FLOOR) == ("2.47.3", "8.14.1")


@pytest.mark.parametrize(
    ("git", "curl", "expect"),
    [
        ("1:2.47.2-0+deb13u1", "8.14.1-2", "git 1:2.47.2-0+deb13u1 is below"),
        ("1:2.47.3-0+deb13u1", "8.14.0-1", "libcurl3t64-gnutls 8.14.0-1 is below"),
        ("1:2.43.0-1ubuntu7", "8.5.0-2", "git 1:2.43.0-1ubuntu7 is below"),
    ],
)
def test_a_package_below_its_floor_is_a_problem(git: str, curl: str, expect: str) -> None:
    table = {**TRIXIE, ("-W", "-f=${Version}", "git"): git, ("-W", "-f=${Version}", "libcurl3t64-gnutls"): curl}
    assert any(expect in p for p in floor.check(fake(table)))


def test_the_libcurl_package_is_resolved_from_gits_dependencies_never_hard_coded() -> None:
    older = {**TRIXIE, ("-W", "-f=${Depends}", "git"): "libcurl3-gnutls (>= 7.56.1), perl",
             ("-W", "-f=${Version}", "libcurl3-gnutls"): "7.88.1-10"}
    assert any("libcurl3-gnutls 7.88.1-10 is below" in p for p in floor.check(fake(older)))
    # a table that answers only for the hard-coded trixie name cannot pass for an image whose git depends on the other one
    assert floor.libcurl_package("libc6, libcurl3-gnutls (>= 1), perl") == "libcurl3-gnutls"


@pytest.mark.parametrize("depends", ["libc6, perl", "libcurl4 (>= 7), perl", "libcurl3t64-gnutls, libcurl4"])
def test_a_git_with_no_known_single_libcurl_dependency_is_a_problem_not_a_pass(depends: str) -> None:
    table = {**TRIXIE, ("-W", "-f=${Depends}", "git"): depends}
    assert any("libcurl" in p for p in floor.check(fake(table)))


def test_an_image_without_dpkg_is_a_problem_not_a_pass() -> None:
    assert floor.check(fake({})), "an unreadable package database passed"


@pytest.mark.parametrize(("version", "floor_", "ok"), [("1:2.47.3-1", "2.47.3", True), ("2.48.0", "2.47.3", True),
                                                        ("2.9.9", "2.47.3", False), ("1:2.100.0", "2.47.3", True), ("8.14.1-2+deb13u2", "8.14.1", True)])
def test_versions_compare_numerically_not_as_text(version: str, floor_: str, ok: bool) -> None:
    assert floor.at_least(version, floor_) is ok


def test_no_product_code_loads_libcurl_through_ctypes() -> None:
    """The version of libcurl is read from the package database and from ``git version --build-options``, never by loading it."""
    pattern = re.compile(r"ctypes[^\n]*curl|curl[^\n]*ctypes|CDLL\([^)]*curl|find_library\([^)]*curl", re.IGNORECASE)
    roots = [ROOT / "backend/python/app/connectors/core/base/content_cache", ROOT / "backend/python/app/connectors/sources/github_teams",
             ROOT / "backend/python/harness_core/repos"]
    scanned = 0
    for root in roots:
        for path in root.rglob("*.py"):
            scanned += 1
            assert not pattern.search(path.read_text("utf-8")), f"{path} loads libcurl through ctypes"
    assert scanned > 10


def test_the_script_runs_as_the_image_step_runs_it_and_fails_closed_without_dpkg() -> None:
    env = {"PATH": "/nonexistent"}
    done = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, env=env, check=False)
    assert done.returncode != 0 and "cannot read the packages" in done.stderr


def test_the_arm64_image_workflow_runs_the_script_in_the_built_image() -> None:
    text = (ROOT / ".github/workflows/arm64-smoke.yml").read_text("utf-8")
    assert "scripts/check_image_git_floor.py" in text and 'pipeshubai/pipeshub-ai:${CI_TAG}' in text
    assert "scripts/check_image_git_floor.py" in text.split("paths:", 1)[1].split("schedule:", 1)[0], "a change to the check does not run it"
