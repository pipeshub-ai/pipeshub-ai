"""What a store move covers. This build moves the whole install, so it has one scope, and each stage refuses any other before it acts."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, cast


class ScopeNotSupported(ValueError):
    """A scope this build cannot move."""


class MigrationScope(Protocol):
    def id(self) -> str: ...

    def org_ids(self) -> frozenset[str] | Literal["all"]: ...


@dataclass(frozen=True)
class _Install:
    def id(self) -> str:
        return "install"

    def org_ids(self) -> Literal["all"]:
        return "all"


INSTALL: MigrationScope = _Install()


def require_all(scope: MigrationScope) -> None:
    if scope.org_ids() != "all":
        raise ScopeNotSupported(f"scope {scope.id()!r}: this build moves the whole install only")


def resolve(arg: str | None) -> MigrationScope:
    """The scope a ``--scope`` value names (``None``: none given), as ``app.edition.migration_scope`` resolves it."""
    from app import edition

    return cast("MigrationScope", edition.migration_scope(arg))
