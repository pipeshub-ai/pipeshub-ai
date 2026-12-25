#!/usr/bin/env python3
"""Name a base image by the digest releases build from (contracts/supply-chain/release-bases.json).

    python3 -I scripts/base_ref.py runtime [--repository ghcr.io/owner/name]

CI builds on these, so a pull request that moves a digest is built on the new base. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASES = Path(__file__).resolve().parent.parent / "contracts" / "supply-chain" / "release-bases.json"


def base_ref(tag: str, repository: str | None = None, bases: Path = BASES) -> str:
    """`tag` of the base image by its pinned digest, at the file's own repository or at a copy of it."""
    pins = json.loads(bases.read_text(encoding="utf-8"))
    return f"{repository or pins['repository']}@{pins['digests'][tag]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tag")
    parser.add_argument("--repository")
    args = parser.parse_args(argv)
    print(base_ref(args.tag, args.repository))
    return 0


if __name__ == "__main__":
    sys.exit(main())
