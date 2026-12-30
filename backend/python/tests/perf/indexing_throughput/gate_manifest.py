"""Which gate tests ``perf-vector-write.yml`` runs, read from ``vector_write_gates.json``.

``python -m tests.perf.indexing_throughput.gate_manifest <gate>`` (from ``backend/python``) prints the paths of the gate's built tests,
one per line, for pytest. It exits 2 when a test marked built is missing (a renamed or deleted gate must fail the job, never be skipped),
3 for an unknown gate. A test not yet built is reported on stderr as a workflow notice.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MANIFEST = Path(__file__).with_name("vector_write_gates.json")
ROOT = Path(__file__).resolve().parents[3]  # backend/python


class UnknownGate(KeyError):
    """The gate name is not in the manifest."""


class GateTestMissing(FileNotFoundError):
    """A test the manifest marks as built does not exist."""


def load() -> dict:
    return json.loads(MANIFEST.read_text())


def gates() -> list[str]:
    return [k for k in load() if not k.startswith("_")]


def entries(gate: str) -> list[dict]:
    manifest = load()
    if gate.startswith("_") or gate not in manifest:
        raise UnknownGate(gate)
    return manifest[gate]


def built_paths(gate: str, root: Path | None = None) -> list[str]:
    """The built tests of ``gate``; raises ``GateTestMissing`` for one that is marked built and absent."""
    root = ROOT if root is None else root
    paths = []
    for e in entries(gate):
        if e["built"]:
            if not (root / e["path"]).is_file():
                raise GateTestMissing(e["path"])
            paths.append(e["path"])
    return paths


def pending_paths(gate: str) -> list[str]:
    return [e["path"] for e in entries(gate) if not e["built"]]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: gate_manifest <gate>", file=sys.stderr)
        return 3
    try:
        paths = built_paths(argv[0])
    except UnknownGate:
        print(f"unknown gate {argv[0]!r}; known: {', '.join(gates())}", file=sys.stderr)
        return 3
    except GateTestMissing as e:
        print(f"::error::gate test marked built is missing: {e}", file=sys.stderr)
        return 2
    for p in pending_paths(argv[0]):
        print(f"::notice::gate test not built yet: {p}", file=sys.stderr)
    for path in paths:       # one per line; no paths prints nothing at all (an empty line would be read as a path)
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
