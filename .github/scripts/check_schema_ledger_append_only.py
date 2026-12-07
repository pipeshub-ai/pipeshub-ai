#!/usr/bin/env python3
"""Fail if a line of the schema pin ledger that is on the base branch was changed or removed.

Usage: check_schema_ledger_append_only.py <base-ref> [<ledger-path>]

The ledger lists every shipped schema rule hash, and shipped entries never change. A conflict resolved with "take
theirs" rewrites a line and still passes the unit tests, so this compares against the base branch's copy: only
added lines are allowed. Needs a checkout deep enough to hold the merge base (fetch-depth: 0).
"""

from __future__ import annotations

import os
import subprocess
import sys

DEFAULT_LEDGER = "backend/python/tests/unit/schema/schema_pins.ledger"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def rewritten_lines(base_ref: str, ledger: str = DEFAULT_LEDGER) -> list[str]:
    """Base-branch entries (comments are free to change) that are gone from the working copy; empty when the file only grew."""
    os.chdir(_git("rev-parse", "--show-toplevel").strip())
    spec = f"{_git('merge-base', base_ref, 'HEAD').strip()}:{ledger}"
    try:
        base = _git("show", spec)
    except subprocess.CalledProcessError:
        return []  # the base branch has no ledger yet: nothing shipped to protect
    with open(ledger, encoding="utf-8") as fh:
        current = set(fh.read().splitlines())
    return [
        line
        for line in base.splitlines()
        if line.strip() and not line.lstrip().startswith("#") and line not in current
    ]


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        sys.stderr.write(__doc__ or "")
        return 2
    gone = rewritten_lines(argv[1], *argv[2:])
    for line in gone:
        sys.stderr.write(f"ledger line changed or removed: {line}\n")
    return 1 if gone else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
