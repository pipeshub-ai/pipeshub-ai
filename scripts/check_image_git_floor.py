#!/usr/bin/env python3
"""The app image's git and libcurl package floors for the GitHub connector's git mode (stdlib only, so it runs in the image).

    docker run --rm --entrypoint python3 -v "$PWD/scripts/check_image_git_floor.py:/check.py:ro" <image> /check.py

The startup probe checks git's own version and behaviour; the libcurl that git links is a Debian package, which git does not
always print, so the image CI checks it here. The libcurl package is not hard-coded: it is the one ``git`` depends on
(``libcurl3t64-gnutls`` on trixie, ``libcurl3-gnutls`` before it), found from ``dpkg -s git``, then checked against its floor.
Exit 0 when both are at or above their floors; non-zero, with the reason, otherwise.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable

# The package versions the connector's git mode was built and measured against on the image's Debian release (trixie).
GIT_FLOOR = "2.47.3"
LIBCURL_FLOOR = "8.14.1"
LIBCURL_PACKAGE = re.compile(r"^libcurl3(?:t64)?-gnutls$")

Runner = Callable[[list[str]], str]


def upstream(version: str) -> tuple[int, ...]:
    """The numeric upstream part of a Debian version: ``1:2.47.3-0+deb13u1`` -> (2, 47, 3)."""
    without_epoch = version.split(":", 1)[-1]
    core = re.match(r"\d+(?:\.\d+)*", without_epoch)
    if core is None:
        raise ValueError(f"not a Debian version: {version!r}")
    return tuple(int(part) for part in core.group(0).split("."))


def at_least(version: str, floor: str) -> bool:
    return upstream(version) >= upstream(floor)


def libcurl_package(depends: str) -> str:
    """The libcurl package named in a ``Depends:`` value; raises when git depends on none or on a name this check does not know."""
    names = [alt.split("(")[0].strip() for dep in depends.split(",") for alt in dep.split("|")]
    found = [n for n in names if n.startswith("libcurl")]
    if len(found) != 1 or not LIBCURL_PACKAGE.match(found[0]):
        raise ValueError(f"git's dependencies name {found or 'no libcurl package'}, expected one libcurl3[t64]-gnutls")
    return found[0]


def dpkg(args: list[str]) -> str:
    return subprocess.run(["dpkg-query", *args], capture_output=True, text=True, check=True).stdout.strip()


def installed_version(package: str, run: Runner) -> str:
    return run(["-W", "-f=${Version}", package])


def git_depends(run: Runner) -> str:
    return run(["-W", "-f=${Depends}", "git"])


def check(run: Runner = dpkg) -> list[str]:
    """The problems found, none when the image meets both floors."""
    problems: list[str] = []
    try:
        git = installed_version("git", run)
        if not at_least(git, GIT_FLOOR):
            problems.append(f"git {git} is below the floor {GIT_FLOOR}")
        package = libcurl_package(git_depends(run))
        curl = installed_version(package, run)
        if not at_least(curl, LIBCURL_FLOOR):
            problems.append(f"{package} {curl} is below the floor {LIBCURL_FLOOR}")
    except (ValueError, subprocess.CalledProcessError, OSError) as err:
        problems.append(f"cannot read the packages: {err}")
    return problems


def main() -> int:
    problems = check()
    for problem in problems:
        sys.stderr.write(f"image package floor: {problem}\n")
    if not problems:
        sys.stdout.write(f"image package floor: git >= {GIT_FLOOR} and its libcurl >= {LIBCURL_FLOOR}\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
