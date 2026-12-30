"""Version checks for the contracts an edition or a pack implements (domain packs, attribute extractors, field grants).

A contract is ``major.minor``: a minor only adds, a major may break. Which majors a release loads is a fixed table
per contract, changed by a release and never by a date, so an installation that does not upgrade never loses an
implementation.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping

MajorStatus = Literal["current", "deprecated"]
_VERSION = re.compile(r"^(\d+)\.(\d+)$")


def major_of(version: object) -> str | None:
    found = _VERSION.match(str(version))
    return found.group(1) if found else None


def version_of(version: object) -> tuple[int, int] | None:
    """``(major, minor)`` as numbers, so "1.00" and "1.0" are one version; None when not ``major.minor``."""
    found = _VERSION.match(str(version))
    return (int(found.group(1)), int(found.group(2))) if found else None


def check_contract(name: str, version: object, supported_majors: Mapping[str, MajorStatus], *,
                   serves: str) -> list[str]:
    """Why an implementation of contract ``name`` declaring ``version`` cannot load here; empty when it can.
    ``serves`` is the version this release publishes, named in the refusal so its author knows what to target."""
    major = major_of(version)
    if major is None:
        return [f"contract_version {str(version)!r} is not major.minor"]
    if major not in supported_majors:
        return [f"targets contract {version}, PipesHub serves {serves} "
                f"(majors {', '.join(sorted(supported_majors, key=int))})"]
    return []


def is_deprecated(version: object, supported_majors: Mapping[str, MajorStatus]) -> bool:
    return supported_majors.get(major_of(version) or "") == "deprecated"
