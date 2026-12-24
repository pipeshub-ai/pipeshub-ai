"""Split the GitLab simulator suite (backend/python/tests/integration/gitlab_simulated) that backend-matrix.yml runs on each graph
store into shards.

One job per store ran the whole suite; with the git listing, dates and contents tests (#8182) its tests take about 80 minutes on
Neo4j and more on ArangoDB, and a job adds about 6 minutes of set-up before its 45-minute limit. Each store now runs the suite in SHARD_COUNT jobs
(`gitlab · neo4j (k/n)`).

Every test file of the suite runs in exactly one shard: shards 1 to n-1 run the files NAMED gives them, and the last shard runs
every file they do not name, so a new simulator test runs without editing this file. The graph_free tests (no graph store,
selected only by the Neo4j jobs) therefore still run once. scripts/test_gitlab_shards.py checks that every named file exists,
none is named twice, and the workflow runs every shard on both stores.

Run (from anywhere): python3 scripts/gitlab_shards.py <k>/<n> prints shard k's test files, relative to backend/python.

To rebalance, move files between shards so each shard job's time is about even. The seconds next to each file are its Neo4j /
ArangoDB test time where both were measured (minutes), noted above NAMED. Keep a shard's tests below about 30 minutes on the slower
store. test_gitlab_sim_git_walk_move.py is a shard of its own: 21 cases of 60 to 80 seconds each, the largest single file.
"""

from __future__ import annotations

import sys
from pathlib import Path

PYTHON_ROOT = Path(__file__).resolve().parent.parent / "backend" / "python"
SUITE = "tests/integration/gitlab_simulated"

SHARD_COUNT = 5

_S = SUITE + "/test_gitlab_sim_"

# Minutes, Neo4j / ArangoDB: the files up to git_shapes from the gitlab jobs of nightly run 50960583147 (2026-12-22, file to file on
# the progress lines; ArangoDB within a minute of Neo4j there), the rest from local runs of single files (ArangoDB with other runs
# beside it, so high). Job times of #8402's first CI run (set-up included), Neo4j / ArangoDB: 32 / 32, 24 / 24, 25 / 38, 24 / 20,
# 14 / 16; walk_resume.py (about 6 / 8 min of tests) then moved from shard 3 to the last shard, which runs every file not named here.
NAMED: dict[int, tuple[str, ...]] = {
    1: (
        _S + "git_walk_move.py",  # 21 / 28
    ),
    2: (
        _S + "git_walk_moving_head.py",  # 10.5 / -
        _S + "walk_encoded_names.py",  # 0.8 / 0.7
        _S + "stream_pause.py",  # 0.7 / 0.8
        _S + "pin_include.py",  # 0.6 / 0.6
        _S + "pin_include_edges.py",  # 0.5 / 0.6
        _S + "resilience.py",  # 0.6 / 0.7
        _S + "incomplete_sync.py",  # 0.3 / 0.3
        _S + "security.py",  # 0.2 / 0.3
        _S + "raw_download.py",  # 0.1 / 0.1
        _S + "smoke.py",  # 0.1 / 0.1
    ),
    3: (
        _S + "sync.py",  # 8.2 / 9.4
        _S + "large_delta.py",  # 2.7 / 5.1
        _S + "harness.py",  # 0.1 / no ArangoDB case
        _S + "work_item_reads.py",  # 0.2 / no ArangoDB case
    ),
    4: (
        _S + "fix_safety.py",  # 4.9
        _S + "deletion.py",  # 4.0
        _S + "git_content.py",  # 3.1
        _S + "features.py",  # 2.6
        _S + "authenticator.py",  # 0.3
    ),
}


def discovered() -> list[str]:
    """Every test file of the suite, relative to backend/python, in name order."""
    return sorted(p.relative_to(PYTHON_ROOT).as_posix() for p in (PYTHON_ROOT / SUITE).glob("test_*.py"))


def shard_files(shard: int, files: list[str]) -> list[str]:
    """The files of `files` that `shard` runs."""
    if shard == SHARD_COUNT:
        return [f for f in files if not any(f in paths for paths in NAMED.values())]
    return [f for f in files if f in NAMED[shard]]


def main(argv: list[str]) -> int:
    shard, _, count = (argv[0] if len(argv) == 1 else "").partition("/")
    if not (shard.isdigit() and count == str(SHARD_COUNT) and 1 <= int(shard) <= SHARD_COUNT):
        sys.stderr.write(f"usage: gitlab_shards.py <k>/{SHARD_COUNT}, 1 <= k <= {SHARD_COUNT}\n")
        return 2
    files = shard_files(int(shard), discovered())
    if not files:
        # pytest given no paths would run every test it finds, not none
        sys.stderr.write(f"shard {argv[0]} has no test files\n")
        return 1
    sys.stdout.write("\n".join(files) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
