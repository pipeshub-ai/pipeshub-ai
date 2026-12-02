"""The frozen copies of earlier releases (``tests/support/old_release``, ``release_before_versioned_rows``, ``release_before_counts``): what each is a copy of.

Each file is the release's own source, with only the package the imports name rewritten. ``RELEASES`` says which commit and path; ``release_source``
reads it from git. The copies are excluded from ruff, so nothing rewrites them, and ``test_frozen_copies`` holds each to the digest of the syntax tree
of the release's source (the pins here are that digest, so the test can also run where git has no history).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.support.ast_pin import ast_digest

SUPPORT = Path(__file__).resolve().parent
REPO_ROOT = SUPPORT.parents[3]
LOCAL_REPO = "backend/python/app/connectors/sources/local_repo"
LOCAL_FOLDER = "backend/python/app/connectors/sources/local_folder"

# copy -> {file: (release commit, path of the file in it)}
RELEASES: dict[str, dict[str, tuple[str, str]]] = {
    "old_release": {
        "store.py": ("a7a5a6b15b", f"{LOCAL_REPO}/store.py"),
        "scan.py": ("a7a5a6b15b", f"{LOCAL_FOLDER}/scan.py"),
        "code_rule.py": ("e080bc2b09", f"{LOCAL_REPO}/code_rule.py"),
    },
    "release_before_versioned_rows": {
        name: ("6ce394db6b", f"{LOCAL_FOLDER if name == 'scan.py' else LOCAL_REPO}/{name}")
        for name in ("store.py", "manifest_db.py", "budget.py", "code_rule.py", "scan.py")
    },
    "release_before_counts": {
        name: ("2df53c9acb", f"{LOCAL_FOLDER if name == 'scan.py' else LOCAL_REPO}/{name}")
        for name in ("store.py", "manifest_db.py", "budget.py", "code_rule.py", "scan.py")
    },
}

# The digest of the syntax tree of each release file (``ast_pin.ast_digest``), computed from git at its commit by ``release_digest``.
PINS: dict[str, dict[str, str]] = {'old_release': {'code_rule.py': 'ac02b63bffeef2e28e4f2aa5091f1b38df678c374ab321b6e399ecbc3e0e7079',
                 'scan.py': '06de3bfb0b1d2837245d20bbeed4e2f636c1e7075927b5263585ab6340aca15f',
                 'store.py': '49f35eb7226affecb5c65f79886fdda34e43473436a3030475bac29536035ea1'},
 'release_before_counts': {'budget.py': 'a8094d2de4ab600c2e6d0241a9f99f697ae67ddd15e2adc98438a5ccf69b24e7',
                           'code_rule.py': 'e3402982da1808b3e5c2db26c33c8e6f433fb2f5621b3a16344cdc063bdb0001',
                           'manifest_db.py': '778701f5c84e529ae9fb851f3622699cdbe49b9281f4d1c957da4c87dde23cb8',
                           'scan.py': '4d35e83919da704f6494441a569886d9c99c1229470232dd3ca526c94e2891a5',
                           'store.py': '87fe0270886130527d852f10a9949c62944b6183a294f8d4775c1ee65bf3f108'},
 'release_before_versioned_rows': {'budget.py': 'a8094d2de4ab600c2e6d0241a9f99f697ae67ddd15e2adc98438a5ccf69b24e7',
                                   'code_rule.py': 'e3402982da1808b3e5c2db26c33c8e6f433fb2f5621b3a16344cdc063bdb0001',
                                   'manifest_db.py': '41e02a7c4320f830cbe277ae129da1484a369cfae23299939cd53315d96b242b',
                                   'scan.py': 'f1c1e26c338d16a437330d06ead5febe4d9aab61158c07fed8e6ba14c3125120',
                                   'store.py': '02f67ad8d0a0a22fe09b3de8eab8b65d3d570ad06c12ad802ecbaecbbfbc16de'}}


def release_source(commit: str, path: str, package: str) -> str | None:
    """The release file at its commit with the package rewritten, or None when git has no such commit here."""
    try:
        text = subprocess.run(["git", "-C", str(REPO_ROOT), "show", f"{commit}:{path}"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return text.replace("app.connectors.sources.local_repo", package).replace("app.connectors.sources.local_folder", package)


def copy_digest(copy: str, name: str) -> str:
    return ast_digest(SUPPORT / copy / name)
