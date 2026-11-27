"""A repository of the cache owned by another uid still reads (S8a TG-36).

A cache volume restored or shared between replicas can hold repositories owned by another uid. git refuses those ("detected
dubious ownership") when it finds the repository from its working directory, so every command of the cache names the repository
in ``safe.directory`` (exactly that path, never ``*``). The test makes git believe the owner is someone else with its own test
knob (``GIT_TEST_ASSUME_DIFFERENT_OWNER``), which needs no privilege; a real second uid needs root.
"""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import git_spawn
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from pathlib import Path

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "r.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True, env={"PATH": os.environ["PATH"]})
    return path


def run_in(repo: Path, argv: list[str], *, other_owner: bool) -> subprocess.CompletedProcess[str]:
    env = git_cli.git_env(repo.parent, reads=True)
    if other_owner:
        env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
    # found from the working directory, as a command run inside the repository finds it
    return subprocess.run(["git", *argv], cwd=repo, env=env, capture_output=True, text=True, check=False)


def test_the_control_git_refuses_a_repository_of_another_owner_without_the_exception(repo: Path) -> None:
    done = run_in(repo, ["cat-file", "-t", EMPTY_TREE], other_owner=True)
    assert done.returncode != 0 and "dubious ownership" in done.stderr, done.stderr
    assert run_in(repo, ["cat-file", "-t", EMPTY_TREE], other_owner=False).returncode == 0, "the repository itself is fine"


def test_the_read_config_names_the_repository_so_another_owner_still_reads(repo: Path) -> None:
    done = run_in(repo, [*git_spawn.read_config(repo), "cat-file", "-t", EMPTY_TREE], other_owner=True)
    assert done.returncode == 0 and done.stdout.strip() == "tree", done.stderr


def test_the_fetch_config_names_the_repository_too(repo: Path) -> None:
    argv = git_spawn.fetch_config(repo, "https://github.com/acme/widgets.git", threads=1)
    done = run_in(repo, [*argv, "cat-file", "-t", EMPTY_TREE], other_owner=True)
    assert done.returncode == 0, done.stderr


def test_the_exception_is_exactly_the_repository_never_a_wildcard(repo: Path) -> None:
    for argv in (git_spawn.read_config(repo), git_spawn.fetch_config(repo, "https://x/y.git", threads=1)):
        values = [argv[i + 1].split("=", 1)[1] for i, a in enumerate(argv[:-1]) if a == "-c" and argv[i + 1].startswith("safe.directory=")]
        assert values == [str(repo)], values


def test_the_exception_of_one_repository_does_not_cover_another(tmp_path: Path, repo: Path) -> None:
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True, env={"PATH": os.environ["PATH"]})
    done = run_in(other, [*git_spawn.read_config(repo), "cat-file", "-t", EMPTY_TREE], other_owner=True)
    assert done.returncode != 0 and "dubious ownership" in done.stderr
