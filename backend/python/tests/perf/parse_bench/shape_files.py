"""Files of the shapes behind the parse memory estimate that ``one_file`` does not make (docs/parse-memory-estimate.md).

    python -m tests.perf.parse_bench.shape_files KIND SIZE_MIB OUT

KIND is a JSON list shape (``json-small-arrays``, ``json-nested-arrays``, ``json-number-arrays``, ``json-short-strings``)
or a Markdown file of one repeated line (``md-dash``, ``md-star``, ``md-plus``, ``md-ordered``, ``md-plain``). Each is
deterministic. Measure the file with ``one_file run`` inside a scope (``spool_matrix``), count its density with
``shape_scan.scan_file`` and compare with ``shape_estimate.estimate``.
"""
from __future__ import annotations

import argparse
import json
import random
from typing import TYPE_CHECKING

from tests.perf.parse_bench import one_file

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

MIB = 1024 * 1024
SEED = 1


def _items(path: Path, target: int, rows: Callable[[random.Random], list]) -> None:
    """``{"items":[...]}`` of chunks of *rows* until *target* bytes."""
    rng = random.Random(SEED)

    def piece(i: int) -> bytes:
        return (b"," if i else b"") + json.dumps(rows(rng), separators=(",", ":"))[1:-1].encode()

    one_file._stream(path, target, b'{"items":[', piece, b"]}")


def _lines(line: str) -> Callable[[Path, int], None]:
    def make(path: Path, target: int) -> None:
        block = (line * 4096).encode()
        one_file._stream(path, target, b"", lambda _i: block)

    return make


JSON_SHAPES: dict[str, Callable[[random.Random], list]] = {
    "json-small-arrays": lambda r: [[r.randint(0, 9)] for _ in range(2000)],
    "json-nested-arrays": lambda r: [[[r.randint(0, 9)]] for _ in range(2000)],
    "json-number-arrays": lambda r: [[r.randint(0, 9) for _ in range(3)] for _ in range(1500)],
    "json-short-strings": lambda r: ["".join(r.choice("abcdefgh") for _ in range(r.randint(2, 4))) for _ in range(3000)],
}
MD_LINES = {
    "md-dash": "- item text here\n", "md-star": "* item text here\n", "md-plus": "+ item text here\n",
    "md-ordered": "1. item text here\n", "md-plain": "item text here\n",
}


def make(kind: str, size_mib: float, out: Path) -> None:
    target = int(size_mib * MIB)
    if kind in JSON_SHAPES:
        _items(out, target, JSON_SHAPES[kind])
    elif kind in MD_LINES:
        _lines(MD_LINES[kind])(out, target)
    else:
        raise SystemExit(f"unknown kind {kind!r}: one of {sorted(JSON_SHAPES) + sorted(MD_LINES)}")


def main() -> None:
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("kind")
    parser.add_argument("size_mib", type=float)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    make(args.kind, args.size_mib, args.out)
    print(json.dumps({"kind": args.kind, "bytes": args.out.stat().st_size}))


if __name__ == "__main__":
    main()
