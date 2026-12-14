"""The git oracle runs against its own scratch repository, whatever repository the caller's environment points git at."""

from __future__ import annotations

from tests.support.git_oracle import GIT_ENV, clean_env


def test_the_variables_that_choose_a_repository_are_dropped() -> None:
    caller = {"GIT_DIR": "/elsewhere/.git", "GIT_WORK_TREE": "/elsewhere", "GIT_INDEX_FILE": "/elsewhere/index", "GIT_OBJECT_DIRECTORY": "/o", "PATH": "/bin"}
    env = clean_env(caller)
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"} & env.keys()
    assert env["PATH"] == "/bin"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_AUTHOR_NAME"] == "o"


def test_the_environment_the_oracle_uses_holds_none_of_them() -> None:
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} & GIT_ENV.keys()
