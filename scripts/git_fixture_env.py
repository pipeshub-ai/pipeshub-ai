"""The environment for git in a test's own throwaway repository.

A caller such as a git hook may export these variables: ``git commit`` exports ``GIT_INDEX_FILE`` to its hooks, and a
linked worktree's hook gets ``GIT_DIR``. ``cwd`` does not override them, so a fixture that inherits them would stage its
files into the caller's index or read the caller's repository.
"""

import os

GIT_CALLER_VARS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                             "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG_COUNT",
                             "GIT_CONFIG_PARAMETERS"})


def fixture_git_env() -> dict[str, str]:
    """The current environment without the caller's repository, index or config, and with a fixed identity."""
    return {**{k: v for k, v in os.environ.items() if k not in GIT_CALLER_VARS},
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
