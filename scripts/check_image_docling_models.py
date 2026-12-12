#!/usr/bin/env python3
"""Checks the Docling PDF models in an app image: every pinned file at its size and sha256, the model cards, the
NOTICE and the two full licence texts, owned by root, readable by everyone and writable by no one but root.

Run it inside the image as the unprivileged user, so the access checks are the ones the services have:

    docker run --rm --user 1000:1000 --entrypoint python3 \\
        -v "$PWD/scripts/check_image_docling_models.py:/check.py:ro" IMAGE /check.py [DIR]

Prints each problem and exits 1; prints ``ok`` and exits 0 when the directory is as the image build left it. An image
built with ``BUNDLE_DOCLING_MODELS=0`` fails it by design.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
for root in ("/app/python", str(_HERE.parents[1] / "backend" / "python") if len(_HERE.parents) > 1 else "/app/python"):
    # An image may ship the app as bytecode only, with docling_models.pyc and no .py.
    module = Path(root) / "app" / "modules" / "parsers" / "pdf" / "docling_models"
    if module.with_suffix(".py").is_file() or module.with_suffix(".pyc").is_file():
        sys.path.insert(0, root)
        break

from app.modules.parsers.pdf import docling_models  # noqa: E402


def check(directory: str) -> list[str]:
    problems = docling_models.verify(directory)
    root = Path(directory)
    if not root.is_dir():
        return problems
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        label = path.relative_to(root).as_posix() or "."
        if info.st_uid != 0:
            problems.append(f"{label}: owner uid {info.st_uid}, expected 0")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            problems.append(f"{label}: writable by group or others")
        if not info.st_mode & stat.S_IROTH or (path.is_dir() and not info.st_mode & stat.S_IXOTH):
            problems.append(f"{label}: not readable by others")
        if os.getuid() != 0 and os.access(path, os.W_OK):
            problems.append(f"{label}: writable by uid {os.getuid()}")
    return problems


def main(argv: list[str]) -> int:
    directory = argv[0] if argv else docling_models.DEFAULT_DIR
    problems = check(directory)
    for problem in problems:
        print(problem, file=sys.stderr)  # noqa: T201 - CLI
    if not problems:
        print(f"{directory}: ok")  # noqa: T201 - CLI
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
