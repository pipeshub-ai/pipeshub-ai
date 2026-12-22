"""IF-1, IF-2: every ``install.sh --flag`` the product or its docs tell an admin to run is a flag the installer takes.

An admin message once named ``./install.sh --enable-engines`` before the installer had that flag; the installer stops on
an option it does not know (``Unknown option``), so the advice could not be followed. The Compose installer's option
parser is the source of truth; the root ``install.sh`` passes every option through to it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from tests.cohesion.support import REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

INSTALLER = REPO_ROOT / "deployment" / "docker-compose" / "install.sh"
# What an admin reads: error texts and their catalogue, UI strings, server messages, the guides.
SCANNED = (
    "contracts",
    "frontend/lib/i18n/locales",
    "frontend/app",
    "backend/nodejs/apps/src",
    "backend/python/app",
    "backend/python/harness_core",
    "docs",
    "deployment",
    "README.md",
    "CONTRIBUTING.md",
)
SUFFIXES = {".md", ".json", ".ts", ".tsx", ".py", ".yaml", ".yml", ".sh"}
# The Compose installer, named as `./install.sh`, `install.sh` or by its path; not another script's own install.sh.
NAMED = re.compile(r"(?<![\w/.-])(?:\./|deployment/docker-compose/)?install\.sh((?:[ \t]+--[a-z0-9][a-z0-9-]*)+)")
CASE_LABEL = re.compile(r"^\s*((?:-[-\w]+\|?)+)\)", re.MULTILINE)


def installer_flags() -> frozenset[str]:
    labels = CASE_LABEL.findall(INSTALLER.read_text(encoding="utf-8"))
    return frozenset(flag for label in labels for flag in label.split("|") if flag.startswith("--"))


def scanned_files() -> Iterator[Path]:
    for name in SCANNED:
        root = REPO_ROOT / name
        if root.is_file():
            yield root
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in SUFFIXES and "node_modules" not in path.parts:
                yield path


def named_flags(text: str) -> Iterator[str]:
    for match in NAMED.finditer(text):
        yield from re.findall(r"--[a-z0-9][a-z0-9-]*", match.group(1))


def test_if1_the_installer_parser_is_read() -> None:
    assert {"--upgrade", "--install-gvisor", "--yes"} <= installer_flags()


def test_if2_every_named_install_flag_exists() -> None:
    known = installer_flags()
    unknown = sorted(
        f"{path.relative_to(REPO_ROOT)}: install.sh {flag}"
        for path in scanned_files()
        for flag in named_flags(path.read_text(encoding="utf-8", errors="ignore"))
        if flag not in known
    )
    assert not unknown, "install.sh has no such option:\n" + "\n".join(unknown)


def test_if3_the_scan_finds_a_flag_the_installer_does_not_take() -> None:
    text = "Set HARNESS_ENGINE_RUNS=true (Docker Compose: ./install.sh --no-such-flag) and restart."
    assert list(named_flags(text)) == ["--no-such-flag"]
    assert "--no-such-flag" not in installer_flags()
